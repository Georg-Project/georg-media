<?php
// SPDX-License-Identifier: GPL-2.0-or-later
/**
 * WordPress sign-in for Georg (docs/wordpress.md): the browser-facing sign-in endpoint,
 * the "Georg access" profile field, and the signed user/role routes Georg polls.
 *
 * @package GeorgBridge
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'GEORG_BRIDGE_ACCESS_META', 'georg_access' );
define( 'GEORG_BRIDGE_STATE_PATTERN', '/^[A-Za-z0-9_-]{16,128}$/' );

/**
 * Canonicalizes a Georg URL for prefix comparisons: lowercase scheme and host,
 * no default port, and no trailing slash. The path is significant.
 *
 * @param mixed $url URL to normalize.
 * @return string|null
 */
function georg_bridge_normalize_georg_url( $url ) {
	if ( ! is_string( $url ) ) {
		return null;
	}
	$raw = trim( $url );
	if ( ! preg_match( '#^([A-Za-z][A-Za-z0-9+.-]*)://#', $raw, $matches ) ) {
		return null;
	}
	$raw   = strtolower( $matches[1] ) . substr( $raw, strlen( $matches[1] ) );
	$parts = parse_url( $raw );
	if ( false === $parts || empty( $parts['scheme'] ) || empty( $parts['host'] ) ) {
		return null;
	}
	$scheme = strtolower( (string) $parts['scheme'] );
	if ( ! in_array( $scheme, array( 'http', 'https' ), true ) ) {
		return null;
	}
	$host = strtolower( (string) $parts['host'] );
	if ( false !== strpos( $host, ':' ) && '[' !== substr( $host, 0, 1 ) ) {
		$host = '[' . $host . ']';
	}
	$port         = isset( $parts['port'] ) ? (int) $parts['port'] : null;
	$default_port = 'https' === $scheme ? 443 : 80;
	if ( null !== $port && $port !== $default_port ) {
		$host .= ':' . $port;
	}
	$path = isset( $parts['path'] ) ? rtrim( (string) $parts['path'], '/' ) : '';
	return $scheme . '://' . $host . $path;
}

/**
 * The configured Georg base URL (normalized, with one trailing slash), or null.
 *
 * @return string|null
 */
function georg_bridge_georg_url() {
	if ( ! defined( 'GEORG_BRIDGE_GEORG_URL' ) ) {
		return null;
	}
	$url = georg_bridge_normalize_georg_url( GEORG_BRIDGE_GEORG_URL );
	return null === $url ? null : $url . '/';
}

/**
 * Whether a return URL belongs to the configured Georg instance.
 *
 * @param string $return Return URL from the sign-in request.
 * @return bool
 */
function georg_bridge_valid_return( $return ) {
	$base       = georg_bridge_georg_url();
	$normalized = georg_bridge_normalize_georg_url( $return );
	return null !== $base && null !== $normalized && 0 === strpos( $normalized, $base );
}

/**
 * The capability that lets a user publish sermons on this site.
 *
 * @return string
 */
function georg_bridge_publish_capability() {
	$type = get_post_type_object( GEORG_BRIDGE_POST_TYPE );
	return $type && isset( $type->cap->publish_posts ) ? $type->cap->publish_posts : 'publish_posts';
}

/**
 * Whether a user is a website administrator.
 *
 * @param WP_User $user User.
 * @return bool
 */
function georg_bridge_is_site_admin( $user ) {
	return user_can( $user, 'manage_options' );
}

/**
 * A user's effective Georg role: the georg_access user meta when set, else the default
 * from their WordPress capabilities (docs/wordpress.md).
 *
 * @param WP_User $user User.
 * @return string One of none/viewer/reviewer/admin.
 */
function georg_bridge_effective_role( $user ) {
	if ( function_exists( 'georg_bridge_is_managed_user' ) && georg_bridge_is_managed_user( $user ) ) {
		return 'none';
	}
	$set = get_user_meta( $user->ID, GEORG_BRIDGE_ACCESS_META, true );
	if ( is_string( $set ) && in_array( $set, GEORG_BRIDGE_AUTH_ROLES, true ) ) {
		return $set;
	}
	if ( georg_bridge_is_site_admin( $user ) ) {
		return 'admin';
	}
	if ( user_can( $user, georg_bridge_publish_capability() ) ) {
		return 'reviewer';
	}
	return 'none';
}

/**
 * Whether a website administrator's effective Georg role is below admin; they can always
 * grant themselves access, so their listed role is not a security boundary.
 *
 * @param WP_User $user User.
 * @return bool
 */
function georg_bridge_potential_admin( $user ) {
	return georg_bridge_is_site_admin( $user ) && 'admin' !== georg_bridge_effective_role( $user );
}

/**
 * How many users would have effective Georg admin if $user_id's role were $override
 * (or the user were ignored entirely with $override null).
 *
 * @param int         $user_id  User whose role changes.
 * @param string|null $override Effective role to count them with; null counts them as none.
 * @return int
 */
function georg_bridge_admin_count_after( $user_id, $override ) {
	$count = 0;
	foreach ( get_users( array( 'fields' => array( 'ID' ) ) ) as $row ) {
		$id = (int) $row->ID;
		if ( $id === (int) $user_id ) {
			$role = null === $override ? 'none' : $override;
		} else {
			$role = georg_bridge_effective_role( get_user_by( 'id', $id ) );
		}
		if ( 'admin' === $role ) {
			++$count;
		}
	}
	return $count;
}

/**
 * The "Georg access" field on user profiles, editable only by users who can edit_users.
 *
 * @param WP_User $user Profile being shown.
 */
function georg_bridge_profile_field( $user ) {
	$editable  = current_user_can( 'edit_users' );
	$set       = get_user_meta( $user->ID, GEORG_BRIDGE_ACCESS_META, true );
	$set       = is_string( $set ) && in_array( $set, GEORG_BRIDGE_AUTH_ROLES, true ) ? $set : '';
	$effective = georg_bridge_effective_role( $user );
	?>
	<h2><?php esc_html_e( 'Georg' ); ?></h2>
	<table class="form-table" role="presentation">
		<tr>
			<th><label for="georg_access"><?php esc_html_e( 'Georg access' ); ?></label></th>
			<td>
				<?php if ( $editable ) : ?>
				<select name="georg_access" id="georg_access">
					<option value="" <?php selected( '', $set ); ?>><?php esc_html_e( 'Default from WordPress role' ); ?></option>
					<?php foreach ( GEORG_BRIDGE_AUTH_ROLES as $role ) : ?>
					<option value="<?php echo esc_attr( $role ); ?>" <?php selected( $role, $set ); ?>><?php echo esc_html( ucfirst( $role ) ); ?></option>
					<?php endforeach; ?>
				</select>
				<?php else : ?>
				<span><?php echo esc_html( $set ? ucfirst( $set ) : __( 'Default from WordPress role' ) ); ?></span>
				<?php endif; ?>
				<p class="description">
					<?php
					$note = sprintf(
						/* translators: %s: effective Georg role */
						__( 'Effective access: %s.' ),
						ucfirst( $effective )
					);
					if ( georg_bridge_potential_admin( $user ) ) {
						/* translators: %s: effective Georg role */
						$note = sprintf( __( '%s (website admin, can give themselves Georg admin)' ), ucfirst( $effective ) );
					}
					echo esc_html( $note );
					?>
				</p>
			</td>
		</tr>
	</table>
	<?php
}
add_action( 'show_user_profile', 'georg_bridge_profile_field' );
add_action( 'edit_user_profile', 'georg_bridge_profile_field' );

/**
 * Saves the "Georg access" field, refusing a change that leaves no effective Georg admin.
 *
 * @param int $user_id User being saved.
 * @return bool|WP_Error False when there was nothing to save.
 */
function georg_bridge_save_profile_field( $user_id ) {
	if ( ! current_user_can( 'edit_users' ) || ! isset( $_POST['georg_access'] ) ) {
		return false;
	}
	$value = sanitize_text_field( wp_unslash( $_POST['georg_access'] ) );
	if ( '' !== $value && ! in_array( $value, GEORG_BRIDGE_AUTH_ROLES, true ) ) {
		return false;
	}
	$current = get_user_meta( $user_id, GEORG_BRIDGE_ACCESS_META, true );
	$current = is_string( $current ) ? $current : '';
	if ( $value === $current ) {
		return false;
	}
	if ( georg_bridge_admin_count_after( $user_id, '' === $value ? null : $value ) < 1 ) {
		return new WP_Error(
			'georg_no_admin',
			__( 'This change would leave no user with Georg admin access; it was not saved.', 'georg-bridge' )
		);
	}
	if ( '' === $value ) {
		delete_user_meta( $user_id, GEORG_BRIDGE_ACCESS_META );
	} else {
		update_user_meta( $user_id, GEORG_BRIDGE_ACCESS_META, $value );
	}
	return true;
}

/**
 * personal_options_update / edit_user_profile_update hook: shows the refusal as an
 * admin notice because the hooks cannot return an error.
 *
 * @param int $user_id User being saved.
 */
function georg_bridge_profile_update( $user_id ) {
	$result = georg_bridge_save_profile_field( $user_id );
	if ( is_wp_error( $result ) ) {
		set_transient( 'georg_bridge_profile_error_' . get_current_user_id(), $result->get_error_message(), 60 );
	}
}
add_action( 'personal_options_update', 'georg_bridge_profile_update' );
add_action( 'edit_user_profile_update', 'georg_bridge_profile_update' );

/**
 * Shows a refused "Georg access" change on the profile page.
 */
function georg_bridge_profile_notices() {
	$key    = 'georg_bridge_profile_error_' . get_current_user_id();
	$message = get_transient( $key );
	if ( is_string( $message ) && $message ) {
		delete_transient( $key );
		printf( '<div class="notice notice-error"><p>%s</p></div>', esc_html( $message ) );
	}
}
add_action( 'admin_notices', 'georg_bridge_profile_notices' );

/**
 * Browser sign-in for Georg: the user arrives here from Georg's /login.
 * Not logged in: bounced through wp-login.php and back.
 *
 * GET parameters: state (bound to the Georg browser session), return (Georg callback,
 * must be under GEORG_BRIDGE_GEORG_URL), key_id (the key Georg verifies with).
 */
function georg_bridge_sign_in() {
	$keys = georg_bridge_keys();
	$base = georg_bridge_georg_url();
	if ( null === $keys || null === $base ) {
		wp_die( esc_html__( 'georg-bridge is not configured for Georg sign-in.', 'georg-bridge' ), '', array( 'response' => 503 ) );
	}
	if ( ! is_user_logged_in() ) {
		$params = array(
			'action' => 'georg_sign_in',
			'state'  => isset( $_GET['state'] ) ? sanitize_text_field( wp_unslash( $_GET['state'] ) ) : '', // phpcs:ignore WordPress.Security.NonceVerification.Recommended
			'return' => isset( $_GET['return'] ) ? esc_url_raw( wp_unslash( $_GET['return'] ) ) : '', // phpcs:ignore WordPress.Security.NonceVerification.Recommended
			'key_id' => isset( $_GET['key_id'] ) ? sanitize_text_field( wp_unslash( $_GET['key_id'] ) ) : '', // phpcs:ignore WordPress.Security.NonceVerification.Recommended
		);
		wp_redirect( wp_login_url( add_query_arg( $params, admin_url( 'admin-post.php' ) ) ) );
		exit;
	}
	$state  = isset( $_GET['state'] ) ? sanitize_text_field( wp_unslash( $_GET['state'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
	$return = isset( $_GET['return'] ) ? esc_url_raw( wp_unslash( $_GET['return'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
	$key_id = isset( $_GET['key_id'] ) ? sanitize_text_field( wp_unslash( $_GET['key_id'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
	$fail   = function ( $message ) {
		wp_die( esc_html( $message ), '', array( 'response' => 400 ) );
	};
	if ( ! preg_match( GEORG_BRIDGE_STATE_PATTERN, $state ) ) {
		$fail( 'Missing or malformed state.' );
	}
	if ( ! georg_bridge_valid_return( $return ) ) {
		$fail( 'The return URL is not the configured Georg instance.' );
	}
	if ( ! isset( $keys[ $key_id ] ) ) {
		$fail( 'Unknown key id.' );
	}
	$user = wp_get_current_user();
	$now  = time();
	$payload = array(
		'aud'          => 'georg_sign_in',
		'wp_user_id'   => (int) $user->ID,
		'login'        => (string) $user->user_login,
		'display_name' => (string) $user->display_name,
		'email'        => (string) $user->user_email,
		'role'         => georg_bridge_effective_role( $user ),
		'iat'          => $now,
		'exp'          => $now + GEORG_BRIDGE_AUTH_LIFETIME,
		'state'        => $state,
		'return'       => $return,
		'jti'          => georg_bridge_auth_b64url_encode( random_bytes( 16 ) ),
	);
	$assertion = georg_bridge_auth_sign( $payload, $key_id, $keys );
	if ( null === $assertion ) {
		wp_die( 'Could not sign the assertion.', '', array( 'response' => 500 ) );
	}
	$separator = false !== strpos( $return, '?' ) ? '&' : '?';
	wp_redirect( $return . $separator . 'assertion=' . rawurlencode( $assertion ) );
	exit;
}
add_action( 'admin_post_georg_sign_in', 'georg_bridge_sign_in' );
add_action( 'admin_post_nopriv_georg_sign_in', 'georg_bridge_sign_in' );

/**
 * Verifies a Georg sign-out assertion and its return URL.
 *
 * @param string $assertion Assertion from Georg.
 * @param array  $keys      Key id => raw secret bytes.
 * @param int    $now       Current Unix time.
 * @return array georg_bridge_auth_verify() result.
 */
function georg_bridge_sign_out_verify( $assertion, $keys, $now ) {
	$result = georg_bridge_auth_verify( $assertion, $keys, $now, 'georg_sign_out' );
	if ( ! $result['ok'] ) {
		return $result;
	}
	if ( ! georg_bridge_valid_return( $result['payload']['return'] ) ) {
		return array( 'ok' => false, 'error' => 'invalid return URL' );
	}
	return $result;
}

/**
 * Whether a verified sign-out payload names the currently logged-in WordPress user.
 *
 * @param array $payload         Verified sign-out payload.
 * @param int   $current_user_id Current WordPress user id.
 * @return bool
 */
function georg_bridge_sign_out_user_matches( $payload, $current_user_id ) {
	return isset( $payload['wp_user_id'] ) && is_int( $payload['wp_user_id'] ) && $payload['wp_user_id'] === (int) $current_user_id;
}

/**
 * Shows the sign-out failure page. WordPress stays logged in on this path.
 */
function georg_bridge_sign_out_error() {
	$login = site_url( 'wp-login.php?action=logout', 'login' );
	wp_die(
		esc_html__( 'The Georg sign-out request is invalid or expired.', 'georg-bridge' ) .
		'<p><a href="' . esc_url( $login ) . '">' . esc_html__( 'Sign out of WordPress', 'georg-bridge' ) . '</a></p>',
		'',
		array( 'response' => 400 )
	);
}

/**
 * Browser sign-out for Georg: a valid signed request ends the WordPress session and
 * returns the browser to Georg. No WordPress logout confirmation is shown on that path.
 */
function georg_bridge_sign_out() {
	$keys = georg_bridge_keys();
	if ( null === $keys || null === georg_bridge_georg_url() ) {
		georg_bridge_sign_out_error();
	}
	$assertion = isset( $_GET['assertion'] ) ? sanitize_text_field( wp_unslash( $_GET['assertion'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
	$result    = georg_bridge_sign_out_verify( $assertion, $keys, time() );
	if ( ! $result['ok'] ) {
		georg_bridge_sign_out_error();
	}
	if ( is_user_logged_in() ) {
		if ( ! georg_bridge_sign_out_user_matches( $result['payload'], get_current_user_id() ) ) {
			georg_bridge_sign_out_error();
		}
		wp_logout();
	}
	wp_redirect( $result['payload']['return'] );
	exit;
}
add_action( 'admin_post_georg_sign_out', 'georg_bridge_sign_out' );
add_action( 'admin_post_nopriv_georg_sign_out', 'georg_bridge_sign_out' );

/**
 * A user row for the signed users routes.
 *
 * @param WP_User $user User.
 * @return array
 */
function georg_bridge_user_row( $user ) {
	return array(
		'id'              => (int) $user->ID,
		'login'           => (string) $user->user_login,
		'display_name'    => (string) $user->display_name,
		'email'           => (string) $user->user_email,
		'georg_role'      => georg_bridge_effective_role( $user ),
		'potential_admin' => georg_bridge_potential_admin( $user ),
	);
}

/**
 * GET /georg/v1/users (signed): every user's effective Georg role.
 *
 * @return WP_REST_Response
 */
function georg_bridge_list_users() {
	$rows = array();
	foreach ( get_users() as $user ) {
		$rows[] = georg_bridge_user_row( $user );
	}
	return rest_ensure_response(
		array(
			'users'     => $rows,
			'version'   => GEORG_BRIDGE_VERSION,
			'georg_url' => georg_bridge_georg_url(),
		)
	);
}

/**
 * GET /georg/v1/users/<id>/role (signed): one user's effective Georg role.
 *
 * @param WP_REST_Request $request Request.
 * @return WP_REST_Response|WP_Error
 */
function georg_bridge_user_role( $request ) {
	$user = get_user_by( 'id', (int) $request['user_id'] );
	if ( ! $user ) {
		return new WP_Error( 'georg_no_user', __( 'No such user.', 'georg-bridge' ), array( 'status' => 404 ) );
	}
	return rest_ensure_response( georg_bridge_user_row( $user ) );
}
