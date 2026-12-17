<?php
// SPDX-License-Identifier: GPL-2.0-or-later
/**
 * The plugin-managed WordPress user Georg writes as, its request-scoped capabilities,
 * and its presentation on the wp-admin Users screen.
 *
 * @package GeorgBridge
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'GEORG_BRIDGE_MANAGED_USER_META', '_georg_bridge_managed_user' );
define( 'GEORG_BRIDGE_MANAGED_USER_LOGIN', 'georg' );

/**
 * Finds the managed user by its stable marker, never by login name alone.
 *
 * @return WP_User|null
 */
function georg_bridge_find_managed_user() {
	$users = get_users(
		array(
			'meta_key'   => GEORG_BRIDGE_MANAGED_USER_META, // phpcs:ignore WordPress.DB.SlowDBQuery.slow_db_query_meta_key
			'meta_value' => '1', // phpcs:ignore WordPress.DB.SlowDBQuery.slow_db_query_meta_value
			'number'     => 1,
		)
	);
	return $users ? $users[0] : null;
}

/**
 * A free login name for the managed user. The display name is always "Georg"; the
 * login only needs to be unique because the marker meta identifies the account.
 *
 * @return string
 */
function georg_bridge_managed_user_login() {
	foreach ( array( GEORG_BRIDGE_MANAGED_USER_LOGIN, 'georg-bridge' ) as $candidate ) {
		if ( ! username_exists( $candidate ) ) {
			return $candidate;
		}
	}
	for ( $number = 2; $number < 100; ++$number ) {
		$candidate = 'georg-' . $number;
		if ( ! username_exists( $candidate ) ) {
			return $candidate;
		}
	}
	return 'georg-' . wp_generate_password( 8, false, false );
}

/**
 * Creates the managed user when missing and returns it.
 *
 * The account has no role and its users-table password hash is blanked after creation;
 * the login, application-password, and password-reset blocks below are defense in depth.
 *
 * @return WP_User|null Null when WordPress cannot create the user.
 */
function georg_bridge_ensure_managed_user() {
	$user = georg_bridge_find_managed_user();
	if ( $user ) {
		return $user;
	}
	$password = wp_generate_password( 64, true, true );
	$id       = wp_insert_user(
		array(
			'user_login'   => georg_bridge_managed_user_login(),
			'user_pass'    => $password,
			'user_email'   => '',
			'display_name' => 'Georg',
			'nickname'     => 'Georg',
			'role'         => '',
		)
	);
	if ( is_wp_error( $id ) ) {
		return null;
	}
	update_user_meta( $id, GEORG_BRIDGE_MANAGED_USER_META, '1' );
	global $wpdb;
	$wpdb->update( $wpdb->users, array( 'user_pass' => '' ), array( 'ID' => $id ) ); // phpcs:ignore WordPress.DB.DirectDatabaseQuery
	clean_user_cache( $id );
	return get_user_by( 'id', $id );
}

/**
 * Activation callback: create the managed user.
 */
function georg_bridge_activate() {
	georg_bridge_ensure_managed_user();
}

/**
 * Create the user lazily for sites that replaced the plugin files while it stayed active.
 */
function georg_bridge_ensure_managed_user_in_admin() {
	georg_bridge_ensure_managed_user();
}
add_action( 'admin_init', 'georg_bridge_ensure_managed_user_in_admin' );

/**
 * Whether a user object or ID is the managed user.
 *
 * @param WP_User|int $user User object or ID.
 * @return bool
 */
function georg_bridge_is_managed_user( $user ) {
	$id = $user instanceof WP_User ? (int) $user->ID : (int) $user;
	return $id && '1' === (string) get_user_meta( $id, GEORG_BRIDGE_MANAGED_USER_META, true );
}

/**
 * The user Georg acts as: GEORG_BRIDGE_USER when it names an existing user, else the
 * managed user.
 *
 * @return WP_User|null
 */
function georg_bridge_actor_user() {
	if ( defined( 'GEORG_BRIDGE_USER' ) && is_string( GEORG_BRIDGE_USER ) && '' !== GEORG_BRIDGE_USER ) {
		$configured = get_user_by( 'login', GEORG_BRIDGE_USER );
		if ( $configured ) {
			return $configured;
		}
	}
	return georg_bridge_ensure_managed_user();
}

/**
 * Records the authenticated bridge user for this PHP request.
 *
 * @param int $user_id User ID.
 */
function georg_bridge_begin_authenticated_request( $user_id ) {
	$GLOBALS['georg_bridge_authenticated_user_id'] = (int) $user_id;
}

/**
 * The user whose HMAC-signed request is being handled, or 0.
 *
 * @return int
 */
function georg_bridge_authenticated_request_user() {
	return isset( $GLOBALS['georg_bridge_authenticated_user_id'] ) ? (int) $GLOBALS['georg_bridge_authenticated_user_id'] : 0;
}

/**
 * Capabilities the managed user needs while a verified bridge request is handled.
 *
 * @return string[]
 */
function georg_bridge_managed_capabilities() {
	$capabilities = array( 'read', 'edit_posts', 'edit_others_posts', 'upload_files' );
	$type         = get_post_type_object( GEORG_BRIDGE_POST_TYPE );
	if ( $type && isset( $type->cap ) ) {
		foreach ( array( 'edit_posts', 'edit_others_posts', 'edit_published_posts', 'edit_private_posts', 'publish_posts', 'read_private_posts', 'create_posts' ) as $name ) {
			if ( isset( $type->cap->$name ) && is_string( $type->cap->$name ) ) {
				$capabilities[] = $type->cap->$name;
			}
		}
	}
	return array_values( array_unique( $capabilities ) );
}

/**
 * Grants the managed user bridge capabilities only for the PHP request whose HMAC
 * signature verified. Outside that request it has no effective capabilities, even if
 * someone has mistakenly assigned it a role.
 *
 * @param bool[]  $allcaps All capabilities the user currently has.
 * @param string[] $caps   Required capabilities (unused).
 * @param array   $args    Capability arguments (unused).
 * @param WP_User $user    User being checked.
 * @return bool[]
 */
function georg_bridge_scoped_caps( $allcaps, $caps, $args, $user ) {
	unset( $caps, $args );
	if ( ! $user instanceof WP_User || ! georg_bridge_is_managed_user( $user ) ) {
		return $allcaps;
	}
	$request_user = georg_bridge_authenticated_request_user();
	if ( ! $request_user || (int) $user->ID !== $request_user ) {
		return array();
	}
	$allcaps = array();
	foreach ( georg_bridge_managed_capabilities() as $capability ) {
		$allcaps[ $capability ] = true;
	}
	return $allcaps;
}
add_filter( 'user_has_cap', 'georg_bridge_scoped_caps', 10, 4 );


/**
 * Ends the bridge actor's request after its REST callbacks finish. This keeps the actor
 * and the managed user's temporary capabilities from leaking into any later code in the
 * same PHP request.
 *
 * @param mixed           $response Response.
 * @param array           $handler  Route handler (unused).
 * @param WP_REST_Request $request  Request.
 * @return mixed
 */
function georg_bridge_end_authenticated_request( $response, $handler, $request ) {
	unset( $handler );
	if ( $request instanceof WP_REST_Request && 0 === strpos( $request->get_route(), '/' . GEORG_BRIDGE_NAMESPACE ) ) {
		unset( $GLOBALS['georg_bridge_authenticated_user_id'] );
		wp_set_current_user( 0 );
	}
	return $response;
}
add_filter( 'rest_request_after_callbacks', 'georg_bridge_end_authenticated_request', 10, 3 );

/**
 * Refuses password, application-password, XML-RPC, and cookie-less REST logins as the
 * managed user. It runs both before and after other authentication callbacks because
 * application passwords are resolved inside the same filter chain.
 *
 * @param WP_User|WP_Error|null $user     Authentication result so far.
 * @param string                $username Username or email, when supplied.
 * @param string                $password Password (unused).
 * @return WP_User|WP_Error|null
 */
function georg_bridge_block_managed_login( $user, $username, $password ) {
	unset( $password );
	if ( $user instanceof WP_User && georg_bridge_is_managed_user( $user ) ) {
		return new WP_Error( 'georg_managed_user', __( 'The Georg user is managed by georg-bridge and cannot sign in.', 'georg-bridge' ) );
	}
	if ( is_string( $username ) && '' !== $username ) {
		$candidate = get_user_by( 'login', $username );
		if ( ! $candidate && is_email( $username ) ) {
			$candidate = get_user_by( 'email', $username );
		}
		if ( $candidate && georg_bridge_is_managed_user( $candidate ) ) {
			return new WP_Error( 'georg_managed_user', __( 'The Georg user is managed by georg-bridge and cannot sign in.', 'georg-bridge' ) );
		}
	}
	return $user;
}
add_filter( 'authenticate', 'georg_bridge_block_managed_login', 1, 3 );
add_filter( 'authenticate', 'georg_bridge_block_managed_login', 100, 3 );

/**
 * Application passwords are unavailable for the managed user; one created directly still cannot authenticate.
 *
 * @param bool    $available Whether application passwords are available.
 * @param WP_User $user      User.
 * @return bool
 */
function georg_bridge_managed_user_application_passwords( $available, $user ) {
	return georg_bridge_is_managed_user( $user ) ? false : $available;
}
add_filter( 'wp_is_application_passwords_available_for_user', 'georg_bridge_managed_user_application_passwords', 10, 2 );

/**
 * The managed user cannot reset its password.
 *
 * @param bool $allow   Whether a reset is allowed.
 * @param int  $user_id User ID.
 * @return bool
 */
function georg_bridge_managed_user_password_reset( $allow, $user_id ) {
	return georg_bridge_is_managed_user( $user_id ) ? false : $allow;
}
add_filter( 'allow_password_reset', 'georg_bridge_managed_user_password_reset', 10, 2 );

/**
 * The wp-admin Users screen's Role cell: keep the WordPress role and append the
 * effective Georg role. The managed account is labeled as plugin-owned instead.
 *
 * @param string[]     $role_list Translated role names keyed by role.
 * @param WP_User|null $user      User in the row, when the WordPress version passes it.
 * @return string[]
 */
function georg_bridge_users_role_list( $role_list, $user = null ) {
	if ( ! $user instanceof WP_User ) {
		return $role_list;
	}
	if ( georg_bridge_is_managed_user( $user ) ) {
		return array( 'georg_bridge_managed' => __( 'Georg (managed by georg-bridge)', 'georg-bridge' ) );
	}
	$role = georg_bridge_effective_role( $user );
	$labels = array(
		'none'     => __( 'No Georg access', 'georg-bridge' ),
		'viewer'   => __( 'Georg viewer', 'georg-bridge' ),
		'reviewer' => __( 'Georg reviewer', 'georg-bridge' ),
		'admin'    => __( 'Georg admin', 'georg-bridge' ),
	);
	if ( isset( $labels[ $role ] ) ) {
		$role_list['georg_access'] = $labels[ $role ];
	}
	return $role_list;
}
add_filter( 'get_role_list', 'georg_bridge_users_role_list', 10, 2 );
