<?php
// SPDX-License-Identifier: GPL-2.0-or-later
/**
 * Command-line tests for the georg_sign_out browser endpoint's validation:
 * `php tests/signout-test.php`. Exits non-zero on failure.
 *
 * @package GeorgBridge
 */

define( 'ABSPATH', __DIR__ . '/' );
define( 'GEORG_BRIDGE_GEORG_URL', 'https://georg.example.org' );

if ( ! function_exists( 'add_action' ) ) {
	/**
	 * Test stub; the hooks are not exercised from the command line.
	 */
	function add_action() {}
}

require __DIR__ . '/../includes/signing.php';
require __DIR__ . '/../includes/auth.php';
require __DIR__ . '/../includes/signin.php';

$georg_failures = 0;

/**
 * Records one check.
 *
 * @param bool   $ok   Whether it passed.
 * @param string $what Description.
 */
function georg_check( $ok, $what ) {
	global $georg_failures;
	echo ( $ok ? 'PASS ' : 'FAIL ' ) . $what . "\n";
	if ( ! $ok ) {
		++$georg_failures;
	}
}

$georg_secret = rtrim( strtr( base64_encode( str_repeat( 'k', 32 ) ), '+/', '-_' ), '=' );
$georg_keys   = georg_bridge_sig_parse_keys( array( 'test-key' => $georg_secret ) );
$georg_now    = 1700000000;

/**
 * A valid sign-out payload.
 *
 * @param array $overrides Field overrides.
 * @return array
 */
function georg_signout_payload( $overrides = array() ) {
	return array_merge(
		array(
			'aud'    => 'georg_sign_out',
			'iat'    => 1700000000,
			'exp'    => 1700000060,
			'return' => 'https://georg.example.org/logged-out',
			'wp_user_id' => 7,
			'jti'    => 'unique-value-1234567',
		),
		$overrides
	);
}

$assertion = georg_bridge_auth_sign( georg_signout_payload(), 'test-key', $georg_keys );
$valid_result = georg_bridge_sign_out_verify( $assertion, $georg_keys, $georg_now );
georg_check( true === $valid_result['ok'], 'valid sign-out assertion verifies' );
georg_check( 'https://georg.example.org/logged-out' === $valid_result['payload']['return'], 'return URL round-trips' );

$expired = georg_bridge_auth_sign( georg_signout_payload( array( 'iat' => $georg_now - 120, 'exp' => $georg_now - 60 ) ), 'test-key', $georg_keys );
$result  = georg_bridge_sign_out_verify( $expired, $georg_keys, $georg_now );
georg_check( false === $result['ok'] && ! empty( $result['expired'] ), 'expired sign-out assertion rejected' );

$wrong_aud = georg_bridge_auth_sign( georg_signout_payload( array( 'aud' => 'georg_sign_in' ) ), 'test-key', $georg_keys );
georg_check( false === georg_bridge_sign_out_verify( $wrong_aud, $georg_keys, $georg_now )['ok'], 'sign-in audience rejected for sign-out' );
georg_check( false === georg_bridge_auth_verify( $assertion, $georg_keys, $georg_now, 'georg_sign_in' )['ok'], 'sign-out audience rejected for sign-in' );

$bad_return = georg_bridge_auth_sign( georg_signout_payload( array( 'return' => 'https://evil.example.org/logged-out' ) ), 'test-key', $georg_keys );
georg_check( false === georg_bridge_sign_out_verify( $bad_return, $georg_keys, $georg_now )['ok'], 'foreign return URL rejected' );
$bad_return = georg_bridge_auth_sign( georg_signout_payload( array( 'return' => 'https://georg.example.org.evil/logged-out' ) ), 'test-key', $georg_keys );
georg_check( false === georg_bridge_sign_out_verify( $bad_return, $georg_keys, $georg_now )['ok'], 'lookalike return host rejected' );

georg_check( 'https://georg.example.org' === georg_bridge_normalize_georg_url( 'HTTPS://GEORG.EXAMPLE.ORG:443/' ), 'Georg URL normalization canonicalizes case, default port, and trailing slash' );
georg_check( true === georg_bridge_valid_return( 'HTTPS://GEORG.EXAMPLE.ORG:443/logged-out' ), 'canonical-equivalent return URL accepted' );
georg_check( georg_bridge_normalize_georg_url( 'https://georg.example.org/georg' ) !== georg_bridge_normalize_georg_url( 'https://georg.example.org' ), 'Georg URL path is significant' );

georg_check( true === georg_bridge_sign_out_user_matches( $valid_result['payload'], 7 ), 'matching WordPress user accepted' );
georg_check( false === georg_bridge_sign_out_user_matches( $valid_result['payload'], 8 ), 'different WordPress user rejected' );

list( $payload_b64, $signature ) = explode( '.', $assertion );
georg_check( false === georg_bridge_sign_out_verify( $payload_b64 . '.' . strrev( $signature ), $georg_keys, $georg_now )['ok'], 'bad signature rejected' );

echo $georg_failures ? "FAILED: {$georg_failures} check(s)\n" : "All checks passed\n";
exit( $georg_failures ? 1 : 0 );
