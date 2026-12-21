package main

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const pairPrefix = "mcm-pair-v1."

type pairing struct {
	URL     string `json:"url"`
	Pin     string `json:"pin"`
	Token   string `json:"token"`
	Expires int64  `json:"expires"`
}

// parsePairing mirrors clients.parse_pairing: the prefix, then unpadded base64url of a JSON object.
func parsePairing(text string) (pairing, error) {
	var p pairing
	text = strings.TrimSpace(text)
	if !strings.HasPrefix(text, pairPrefix) {
		return p, errors.New("not a pairing string")
	}
	raw, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(text[len(pairPrefix):], "="))
	if err != nil {
		return p, errors.New("not a pairing string")
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return p, errors.New("not a pairing string")
	}
	if !strings.HasPrefix(p.URL, "https://") || !strings.HasPrefix(p.Pin, "sha256:") || len(p.Pin) != 71 ||
		!strings.Contains(p.Token, ".") || p.Expires <= 0 {
		return p, errors.New("not a pairing string")
	}
	return p, nil
}

// enrollClient makes this client's key, proves it holds it, and comes back with the certificate the server signed.
func enrollClient(p pairing) (tls.Certificate, int, string, error) {
	var none tls.Certificate
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return none, 0, "", err
	}
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{Subject: pkix.Name{CommonName: "go-seam"}}, key)
	if err != nil {
		return none, 0, "", err
	}
	body, _ := json.Marshal(map[string]string{
		"token": p.Token, "csr": string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE REQUEST", Bytes: der}))})
	reply, err := pinnedClient(p.Pin).Post(p.URL+"/api/v1/enroll", "application/json", bytes.NewReader(body))
	if err != nil {
		return none, 0, "", err
	}
	defer reply.Body.Close()
	raw, _ := io.ReadAll(reply.Body)
	var said struct {
		Error       string `json:"error"`
		Certificate string `json:"certificate"`
	}
	if err := json.Unmarshal(raw, &said); err != nil {
		return none, reply.StatusCode, "", fmt.Errorf("the reply is not JSON")
	}
	if reply.StatusCode != 200 {
		return none, reply.StatusCode, said.Error, nil
	}
	block, _ := pem.Decode([]byte(said.Certificate))
	if block == nil {
		return none, reply.StatusCode, "", errors.New("no certificate in the reply")
	}
	leaf, err := x509.ParseCertificate(block.Bytes)
	if err != nil {
		return none, reply.StatusCode, "", err
	}
	return tls.Certificate{Certificate: [][]byte{block.Bytes}, PrivateKey: key, Leaf: leaf}, 200, "", nil
}

// mutualClient pins the server and always presents its own certificate.
func mutualClient(pin string, mine tls.Certificate) *http.Client {
	client := pinnedClient(pin)
	conf := client.Transport.(*http.Transport).TLSClientConfig
	conf.GetClientCertificate = func(*tls.CertificateRequestInfo) (*tls.Certificate, error) { return &mine, nil }
	return client
}

func pairingText(p pairing) string {
	raw, _ := json.Marshal(p)
	return pairPrefix + base64.RawURLEncoding.EncodeToString(raw)
}

func TestEnrollReadsAPairingStringAndRefusesAnythingElse(t *testing.T) {
	want := pairing{URL: "https://kb.example:8443", Pin: "sha256:" + strings.Repeat("ab", 32), Token: "0011223344556677.secret", Expires: 1800000000}
	got, err := parsePairing(pairingText(want) + "\n")
	if err != nil || got != want {
		t.Fatalf("got %+v, %v", got, err)
	}
	plain := want
	plain.URL = "http://kb.example:8080"
	for _, bad := range []string{"", "mcm-pair-v2.e30", "mcm-pair-v1.", "mcm-pair-v1.!!!", "mcm-pair-v1.e30", pairingText(plain)} {
		if _, err := parsePairing(bad); err == nil {
			t.Fatalf("%q was read as a pairing string", bad)
		}
	}
}

// A server holding another key gets a handshake and not one byte after it.
func TestEnrollSendsNoTokenToAnotherKey(t *testing.T) {
	theirs, expected := selfSigned(t), selfSigned(t)
	ln, err := tls.Listen("tcp", "127.0.0.1:0", &tls.Config{Certificates: []tls.Certificate{theirs}, MinVersion: tls.VersionTLS13})
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	var got atomic.Int64
	var conns atomic.Int64
	done := make(chan struct{}, 8)
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer func() { c.Close(); done <- struct{}{} }()
				conns.Add(1)
				c.SetDeadline(time.Now().Add(3 * time.Second))
				buf := make([]byte, 4096)
				for {
					n, err := c.Read(buf)
					got.Add(int64(n))
					if err != nil {
						return
					}
				}
			}(conn)
		}
	}()
	url := "https://" + ln.Addr().String()
	token := "0011223344556677.this-must-never-be-sent"
	_, _, _, err = enrollClient(pairing{URL: url, Pin: pinOf(expected.Leaf), Token: token, Expires: 1})
	if err == nil || !strings.Contains(err.Error(), errPin.Error()) {
		t.Fatalf("another key was not refused by name: %v", err)
	}
	if strings.Contains(err.Error(), "never-be-sent") {
		t.Fatalf("the refusal repeats the token")
	}
	<-done
	if conns.Load() != 1 || got.Load() != 0 {
		t.Fatalf("%d connections, %d bytes after the handshake; wanted 1 and 0", conns.Load(), got.Load())
	}
	// control: with the right pin the same listener does receive the request, token and all
	_, _, _, _ = enrollClient(pairing{URL: url, Pin: pinOf(theirs.Leaf), Token: token, Expires: 1})
	<-done
	if got.Load() == 0 {
		t.Fatalf("control failed: the listener counts no bytes even under the right pin")
	}
}

func enrollSeam(t *testing.T) pairing {
	t.Helper()
	text := os.Getenv("ENROLL_SEAM_PAIRING")
	if text == "" {
		t.Skip("needs a running server and a pairing string: tests/test_enrollment_seam_438.py gives both")
	}
	p, err := parsePairing(text)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func status(t *testing.T, client *http.Client, url string) (int, string) {
	t.Helper()
	reply, err := client.Get(url)
	if err != nil {
		t.Fatalf("no reply: %v", err)
	}
	defer reply.Body.Close()
	body, _ := io.ReadAll(reply.Body)
	return reply.StatusCode, string(body)
}

func TestEnrolledClientCallsTheRealServer(t *testing.T) {
	p := enrollSeam(t)
	if code, body := status(t, pinnedClient(p.Pin), p.URL+"/api/v1/capabilities"); code != 401 || !strings.Contains(body, "client_certificate_required") {
		t.Fatalf("with no certificate: %d %.80s", code, body)
	}
	mine, code, said, err := enrollClient(p)
	if err != nil || code != 200 {
		t.Fatalf("enrollment: %d %s %v", code, said, err)
	}
	if code, body := status(t, mutualClient(p.Pin, mine), p.URL+"/api/v1/capabilities"); code != 200 || !strings.Contains(body, `"capabilities"`) {
		t.Fatalf("as the enrolled client: %d %.80s", code, body)
	}
	if _, code, said, err := enrollClient(p); err != nil || code != 403 || said != "pairing_refused" {
		t.Fatalf("the token worked twice: %d %s %v", code, said, err)
	}
	stranger := selfSigned(t)
	if reply, err := mutualClient(p.Pin, stranger).Get(p.URL + "/api/v1/capabilities"); err == nil {
		reply.Body.Close()
		t.Fatalf("a certificate the server never signed got a reply: %d", reply.StatusCode)
	}
	other := os.Getenv("ENROLL_SEAM_OTHER_PIN")
	if _, err := mutualClient(other, mine).Get(p.URL + "/api/wrong-pin-probe"); err == nil || !strings.Contains(err.Error(), errPin.Error()) {
		t.Fatalf("another server key was not refused by name: %v", err)
	}
}
