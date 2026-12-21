package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"errors"
	"io"
	"math/big"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

var errPin = errors.New("server key changed or unknown")

func pinOf(cert *x509.Certificate) string {
	sum := sha256.Sum256(cert.RawSubjectPublicKeyInfo)
	return "sha256:" + hex.EncodeToString(sum[:])
}

// pinnedClient trusts one key and nothing else; the check runs before any request is written.
func pinnedClient(pin string) *http.Client {
	conf := &tls.Config{
		MinVersion:         tls.VersionTLS13,
		InsecureSkipVerify: true,
		VerifyConnection: func(cs tls.ConnectionState) error {
			if len(cs.PeerCertificates) == 0 || pinOf(cs.PeerCertificates[0]) != pin {
				return errPin
			}
			return nil
		},
	}
	return &http.Client{Timeout: 20 * time.Second, Transport: &http.Transport{TLSClientConfig: conf}}
}

func selfSigned(t *testing.T) tls.Certificate {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{SerialNumber: big.NewInt(time.Now().UnixNano()), Subject: pkix.Name{CommonName: "t"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key, Leaf: leaf}
}

func TestPinnedClientSendsNothingToAnotherKey(t *testing.T) {
	var asked atomic.Int64
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked.Add(1)
		io.WriteString(w, "ok")
	}))
	mine, other := selfSigned(t), selfSigned(t)
	srv.TLS = &tls.Config{Certificates: []tls.Certificate{mine}, MinVersion: tls.VersionTLS13}
	srv.StartTLS()
	defer srv.Close()

	reply, err := pinnedClient(pinOf(mine.Leaf)).Get(srv.URL + "/right")
	if err != nil {
		t.Fatalf("the right pin was refused: %v", err)
	}
	reply.Body.Close()
	if asked.Load() != 1 {
		t.Fatalf("the right pin reached the server %d times, wanted 1", asked.Load())
	}
	_, err = pinnedClient(pinOf(other.Leaf)).Get(srv.URL + "/wrong")
	if err == nil || !strings.Contains(err.Error(), errPin.Error()) {
		t.Fatalf("another key was not refused by name: %v", err)
	}
	if asked.Load() != 1 {
		t.Fatalf("a request was sent to a server with another key")
	}
}

func seam(t *testing.T) (string, string, string) {
	t.Helper()
	url, pin, other := os.Getenv("IDENTITY_SEAM_URL"), os.Getenv("IDENTITY_SEAM_PIN"), os.Getenv("IDENTITY_SEAM_OTHER_PIN")
	if url == "" || pin == "" || other == "" {
		t.Skip("needs a running server: tests/test_identity_seam_433.py starts one and runs this")
	}
	return url, pin, other
}

func TestPinnedClientTalksToTheRealServer(t *testing.T) {
	url, pin, _ := seam(t)
	reply, err := pinnedClient(pin).Get(url + "/api/v1/capabilities")
	if err != nil {
		t.Fatalf("the server's own pin was refused: %v", err)
	}
	defer reply.Body.Close()
	body, _ := io.ReadAll(reply.Body)
	// #438: the pin gets a client as far as the server; past that it must be paired.
	if reply.StatusCode != 401 || !strings.Contains(string(body), `"client_certificate_required"`) {
		t.Fatalf("status %d, body %.80s", reply.StatusCode, body)
	}
	if reply.TLS == nil || reply.TLS.Version != tls.VersionTLS13 {
		t.Fatalf("not TLS 1.3")
	}
}

func TestPinnedClientRefusesAnotherKeyOnTheRealServer(t *testing.T) {
	url, _, other := seam(t)
	_, err := pinnedClient(other).Get(url + "/api/wrong-pin-probe")
	if err == nil || !strings.Contains(err.Error(), errPin.Error()) {
		t.Fatalf("another key was not refused by name: %v", err)
	}
}
