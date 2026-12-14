<?php
// SPDX-License-Identifier: GPL-2.0-or-later
/**
 * Sign-in and sign-out assertions: short-lived, HMAC-SHA256-signed tokens the browser
 * carries between the WordPress site and Georg (docs/wordpress.md). Pure PHP with no
 * WordPress calls, so tests/auth-test.php can run it from the command line.
 *
 * An assertion is "<base64url payload>.<hex signature>". The payload is a JSON object:
 * v, kid, aud, iat, exp, return, jti, plus the user, role and state fields for a
 * sign-in assertion. The signature is the HMAC of
 * "GEORG-AUTH-SHA256\n<kid>\n<payload>", keyed with the
 * same shared secret as request signing (includes/signing.php).
 *
 * @package GeorgBridge
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'GEORG_BRIDGE_AUTH_ALGORITHM', 'GEORG-AUTH-SHA256' );
define( 'GEORG_BRIDGE_AUTH_LIFETIME', 60 );
define( 'GEORG_BRIDGE_AUTH_VERSION', 1 );
define( 'GEORG_BRIDGE_AUTH_ROLES', array( 'none', 'viewer', 'reviewer', 'admin' ) );

/**
 * Base64url-encodes without padding.
 *
 * @param string $bytes Raw bytes.
 * @return string
 */
function georg_bridge_auth_b64url_encode( $bytes ) {
	return rtrim( strtr( base64_encode( $bytes ), '+/', '-_' ), '=' );
}

/**
 * Base64url-decodes, padding optional.
 *
 * @param string $text Encoded text.
 * @return string|false Raw bytes, or false if the alphabet is wrong.
 */
function georg_bridge_auth_b64url_decode( $text ) {
	if ( ! preg_match( '/^[A-Za-z0-9_-]+={0,2}$/', $text ) ) {
		return false;
	}
	$plain = rtrim( $text, '=' );
	return base64_decode( strtr( $plain, '-_', '+/' ) . str_repeat( '=', ( 4 - strlen( $plain ) % 4 ) % 4 ), true ); // phpcs:ignore WordPress.PHP.DiscouragedPHPFunctions.obfuscation_base64_decode
}

/**
 * The string the assertion signature covers.
 *
 * @param string $key_id      Key id.
 * @param string $payload_b64 Base64url payload.
 * @return string
 */
function georg_bridge_auth_signed_message( $key_id, $payload_b64 ) {
	return implode( "\n", array( GEORG_BRIDGE_AUTH_ALGORITHM, $key_id, $payload_b64 ) );
}

/**
 * Signs a payload with one of the shared keys.
 *
 * @param array  $payload Payload fields (without v/kid; those are added here).
 * @param string $key_id  Key id, present in $keys.
 * @param array  $keys    Key id => raw secret bytes (georg_bridge_sig_parse_keys()).
 * @return string|null The assertion, or null if the key id is unknown or the payload
 *                     cannot be encoded as JSON.
 */
function georg_bridge_auth_sign( $payload, $key_id, $keys ) {
	if ( ! isset( $keys[ $key_id ] ) ) {
		return null;
	}
	$payload = array_merge( array( 'v' => GEORG_BRIDGE_AUTH_VERSION, 'kid' => $key_id ), $payload );
	// phpcs:ignore WordPress.WP.AlternativeFunctions.json_encode_json_encode -- pure PHP for CLI tests.
	$json    = json_encode( $payload, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE );
	if ( ! is_string( $json ) ) {
		return null;
	}
	$payload_b64 = georg_bridge_auth_b64url_encode( $json );
	$signature   = hash_hmac( 'sha256', georg_bridge_auth_signed_message( $key_id, $payload_b64 ), $keys[ $key_id ] );
	return $payload_b64 . '.' . $signature;
}

/**
 * Checks an assertion's shape, audience, and signature; the caller still checks state,
 * replay, and the return URL.
 *
 * @param string $assertion The assertion as received.
 * @param array  $keys      Key id => raw secret bytes.
 * @param int    $now       Current Unix time.
 * @param string $audience  Required "aud" value ("georg_sign_in" or "georg_sign_out").
 * @return array 'ok' => true with 'payload', or 'ok' => false with 'error' (a generic
 *               reason, safe to log) — expired assertions get 'error' => 'expired'.
 */
function georg_bridge_auth_verify( $assertion, $keys, $now, $audience = 'georg_sign_in' ) {
	$invalid = array( 'ok' => false, 'error' => 'invalid assertion' );
	if ( ! is_string( $assertion ) || strlen( $assertion ) > 4096 ) {
		return $invalid;
	}
	$parts = explode( '.', $assertion );
	if ( 2 !== count( $parts ) || ! preg_match( GEORG_BRIDGE_SIG_HEX64_PATTERN, $parts[1] ) ) {
		return $invalid;
	}
	$json = georg_bridge_auth_b64url_decode( $parts[0] );
	if ( false === $json ) {
		return $invalid;
	}
	$payload = json_decode( $json, true );
	if ( ! is_array( $payload ) ) {
		return $invalid;
	}
	$key_id = isset( $payload['kid'] ) && is_string( $payload['kid'] ) ? $payload['kid'] : '';
	if ( ! isset( $keys[ $key_id ] ) || GEORG_BRIDGE_AUTH_VERSION !== ( $payload['v'] ?? null ) ) {
		return $invalid;
	}
	if ( ! isset( $payload['aud'] ) || $audience !== $payload['aud'] ) {
		return $invalid;
	}
	$expected = hash_hmac( 'sha256', georg_bridge_auth_signed_message( $key_id, $parts[0] ), $keys[ $key_id ] );
	if ( ! hash_equals( $expected, $parts[1] ) ) {
		return $invalid;
	}
	foreach ( array( 'iat', 'exp' ) as $field ) {
		if ( ! isset( $payload[ $field ] ) || ! is_int( $payload[ $field ] ) ) {
			return $invalid;
		}
	}
	foreach ( array( 'return', 'jti' ) as $field ) {
		if ( ! isset( $payload[ $field ] ) || ! is_string( $payload[ $field ] ) ) {
			return $invalid;
		}
	}
	if ( 'georg_sign_in' === $payload['aud'] ) {
		if ( ! isset( $payload['wp_user_id'] ) || ! is_int( $payload['wp_user_id'] ) ) {
			return $invalid;
		}
		$str_fields = array( 'login', 'display_name', 'role', 'state' );
		foreach ( $str_fields as $field ) {
			if ( ! isset( $payload[ $field ] ) || ! is_string( $payload[ $field ] ) ) {
				return $invalid;
			}
		}
		if ( isset( $payload['email'] ) && ! is_string( $payload['email'] ) ) {
			return $invalid;
		}
		if ( ! in_array( $payload['role'], GEORG_BRIDGE_AUTH_ROLES, true ) ) {
			return $invalid;
		}
		if ( strlen( $payload['state'] ) < 16 ) {
			return $invalid;
		}
	}
	if ( 'georg_sign_out' === $payload['aud']
		&& ( ! isset( $payload['wp_user_id'] ) || ! is_int( $payload['wp_user_id'] ) ) ) {
		return $invalid;
	}
	if ( strlen( $payload['jti'] ) < 16 ) {
		return $invalid;
	}
	if ( $payload['exp'] <= $now || $payload['exp'] - $payload['iat'] > GEORG_BRIDGE_AUTH_LIFETIME + 5 ) {
		return array( 'ok' => false, 'error' => 'assertion expired', 'expired' => true );
	}
	return array( 'ok' => true, 'payload' => $payload );
}
