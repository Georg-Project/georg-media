<?php
// SPDX-License-Identifier: GPL-2.0-or-later
/**
 * Command-line tests for includes/auth.php: `php tests/auth-test.php`. Exits non-zero
 * on failure.
 *
 * @package GeorgBridge
 */

define( 'ABSPATH', __DIR__ . '/' );
require __DIR__ . '/../includes/signing.php';
require __DIR__ . '/../includes/auth.php';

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
 * A valid payload for signing.
 *
 * @param array $overrides Field overrides.
 * @return array
 */
function georg_payload( $overrides = array() ) {
	return array_merge(
		array(
			'aud'          => 'georg_sign_in',
			'wp_user_id'   => 7,
			'login'        => 'editor',
			'display_name' => 'The Editor',
			'email'        => 'editor@example.org',
			'role'         => 'reviewer',
			'iat'          => 1700000000,
			'exp'          => 1700000060,
			'state'        => 'state-value-123456',
			'return'       => 'https://georg.example.org/login/callback',
			'jti'          => 'unique-value-1234567',
		),
		$overrides
	);
}

// Round-trip.
$assertion = georg_bridge_auth_sign( georg_payload(), 'test-key', $georg_keys );
georg_check( is_string( $assertion ), 'sign produces an assertion' );
$result = georg_bridge_auth_verify( $assertion, $georg_keys, $georg_now );
georg_check( true === $result['ok'], 'valid assertion verifies' );
georg_check( 7 === $result['payload']['wp_user_id'], 'payload round-trips' );
georg_check( 'The Editor' === $result['payload']['display_name'], 'unicode display name round-trips' );

// Unknown key id.
georg_check( null === georg_bridge_auth_sign( georg_payload(), 'unknown', $georg_keys ), 'unknown key id cannot sign' );

// Tampered payload.
list( $payload_b64, $signature ) = explode( '.', $assertion );
$tampered = georg_bridge_auth_verify( $payload_b64 . 'x.' . $signature, $georg_keys, $georg_now );
georg_check( false === $tampered['ok'], 'tampered payload rejected' );

// Tampered signature.
$tampered = georg_bridge_auth_verify( $payload_b64 . '.' . strrev( $signature ), $georg_keys, $georg_now );
georg_check( false === $tampered['ok'], 'tampered signature rejected' );

// Wrong key.
$other_keys = georg_bridge_sig_parse_keys( array( 'test-key' => rtrim( strtr( base64_encode( str_repeat( 'x', 32 ) ), '+/', '-_' ), '=' ) ) );
georg_check( false === georg_bridge_auth_verify( $assertion, $other_keys, $georg_now )['ok'], 'wrong key rejected' );

// Expired and over-long assertions.
$expired = georg_bridge_auth_sign( georg_payload( array( 'iat' => $georg_now - 120, 'exp' => $georg_now - 60 ) ), 'test-key', $georg_keys );
$result  = georg_bridge_auth_verify( $expired, $georg_keys, $georg_now );
georg_check( false === $result['ok'] && ! empty( $result['expired'] ), 'expired assertion rejected as expired' );
$long = georg_bridge_auth_sign( georg_payload( array( 'exp' => $georg_now + 600 ) ), 'test-key', $georg_keys );
georg_check( false === georg_bridge_auth_verify( $long, $georg_keys, $georg_now )['ok'], 'over-long lifetime rejected' );

// Malformed inputs.
georg_check( false === georg_bridge_auth_verify( 'not-an-assertion', $georg_keys, $georg_now )['ok'], 'garbage rejected' );
georg_check( false === georg_bridge_auth_verify( $payload_b64, $georg_keys, $georg_now )['ok'], 'missing signature rejected' );
georg_check( false === georg_bridge_auth_verify( '', $georg_keys, $georg_now )['ok'], 'empty rejected' );

// Missing required fields.
foreach ( array( 'wp_user_id', 'iat', 'exp', 'login', 'display_name', 'role', 'state', 'return', 'jti' ) as $field ) {
	$payload = georg_payload();
	unset( $payload[ $field ] );
	// Sign a doctored payload manually so the missing field reaches the verifier.
	$json        = json_encode( array_merge( array( 'v' => 1, 'kid' => 'test-key' ), $payload ), JSON_UNESCAPED_SLASHES );
	$doctored_b64 = georg_bridge_auth_b64url_encode( $json );
	$sig          = hash_hmac( 'sha256', georg_bridge_auth_signed_message( 'test-key', $doctored_b64 ), $georg_keys['test-key'] );
	georg_check( false === georg_bridge_auth_verify( $doctored_b64 . '.' . $sig, $georg_keys, $georg_now )['ok'], "missing $field rejected" );
}

// Bad role.
$bad_role = georg_bridge_auth_sign( georg_payload( array( 'role' => 'superadmin' ) ), 'test-key', $georg_keys );
georg_check( false === georg_bridge_auth_verify( $bad_role, $georg_keys, $georg_now )['ok'], 'unknown role rejected' );

// Short state/jti.
$short = georg_bridge_auth_sign( georg_payload( array( 'state' => 'abc' ) ), 'test-key', $georg_keys );
georg_check( false === georg_bridge_auth_verify( $short, $georg_keys, $georg_now )['ok'], 'short state rejected' );

// base64url helpers.
georg_check( 'aGk' === georg_bridge_auth_b64url_encode( 'hi' ), 'b64url encode' );
georg_check( 'hi' === georg_bridge_auth_b64url_decode( 'aGk' ), 'b64url decode' );
georg_check( false === georg_bridge_auth_b64url_decode( 'aGk!' ), 'b64url bad alphabet' );

echo $georg_failures ? "FAILED: {$georg_failures} check(s)\n" : "All checks passed\n";
exit( $georg_failures ? 1 : 0 );
