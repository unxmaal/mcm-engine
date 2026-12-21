package main

import (
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
)

var errPin = errors.New("server key changed or unknown")

// pinOf is the one form of a pin: sha256 of the key's Subject Public Key Info, in hex.
func pinOf(cert *x509.Certificate) string {
	sum := sha256.Sum256(cert.RawSubjectPublicKeyInfo)
	return "sha256:" + hex.EncodeToString(sum[:])
}

// pinnedTLS trusts one key and nothing else; the check runs in the handshake, before any request is written.
func pinnedTLS(pin string) *tls.Config {
	return &tls.Config{
		MinVersion:         tls.VersionTLS13,
		InsecureSkipVerify: true,
		VerifyConnection: func(cs tls.ConnectionState) error {
			if len(cs.PeerCertificates) == 0 || pinOf(cs.PeerCertificates[0]) != pin {
				return errPin
			}
			return nil
		},
	}
}
