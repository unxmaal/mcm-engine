package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const goodSecret = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ"

// fakeServer answers enrollment and the API as the real one does, and records what reached it.
type fakeServer struct {
	srv      *httptest.Server
	mine     tls.Certificate
	mu       sync.Mutex
	tokens   []string
	keys     []string
	auth     []string
	calls    int
	known    int
	drop     bool
	refuse   int
	redirect string
	revoked  bool
	pad      int
	reply    func(w http.ResponseWriter, certPEM string)
}

func newFake(t *testing.T) *fakeServer {
	t.Helper()
	f := &fakeServer{mine: selfSigned(t)}
	f.srv = httptest.NewUnstartedServer(http.HandlerFunc(f.serve))
	f.srv.TLS = &tls.Config{Certificates: []tls.Certificate{f.mine}, ClientAuth: tls.RequestClientCert, MinVersion: tls.VersionTLS13}
	f.srv.StartTLS()
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fakeServer) say(w http.ResponseWriter, code int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(body)
}

func (f *fakeServer) serve(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	f.mu.Lock()
	defer f.mu.Unlock()
	f.auth = append(f.auth, r.Header.Get("Authorization"))
	if r.URL.Path != "/api/v1/enroll" {
		f.calls++
		switch {
		case len(r.TLS.PeerCertificates) == 0:
			f.say(w, 401, map[string]string{"error": "client_certificate_required"})
		case f.revoked:
			f.say(w, 403, map[string]string{"error": "revoked"})
		case strings.HasPrefix(r.URL.Path, "/api/v1/call/"):
			w.Header().Set(resultHeader, "text")
			f.say(w, 200, map[string]string{"text": "served " + strings.TrimPrefix(r.URL.Path, "/api/v1/call/")})
		default:
			f.say(w, 200, map[string]any{"instructions": "", "server": map[string]string{"name": "t"}, "capabilities": []any{}})
		}
		return
	}
	var asked struct{ Token, CSR string }
	json.Unmarshal(raw, &asked)
	f.tokens = append(f.tokens, asked.Token)
	if f.redirect != "" {
		http.Redirect(w, r, f.redirect, http.StatusTemporaryRedirect)
		return
	}
	if f.refuse != 0 {
		f.say(w, f.refuse, map[string]string{"error": "pairing_refused"})
		return
	}
	block, _ := pem.Decode([]byte(asked.CSR))
	if block == nil {
		f.say(w, 400, map[string]string{"error": "bad_csr"})
		return
	}
	req, err := x509.ParseCertificateRequest(block.Bytes)
	if err != nil || req.CheckSignature() != nil {
		f.say(w, 400, map[string]string{"error": "bad_csr"})
		return
	}
	spki, _ := x509.MarshalPKIXPublicKey(req.PublicKey)
	f.keys = append(f.keys, base64.StdEncoding.EncodeToString(spki))
	if f.known > 0 {
		f.known--
		f.say(w, 409, map[string]string{"error": "key_known"})
		return
	}
	tmpl := &x509.Certificate{SerialNumber: big.NewInt(time.Now().UnixNano()), NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, f.mine.Leaf, req.PublicKey, f.mine.PrivateKey)
	if err != nil {
		f.say(w, 500, map[string]string{"error": "server_error"})
		return
	}
	if f.drop {
		conn, _, _ := w.(http.Hijacker).Hijack()
		conn.Close()
		return
	}
	certPEM := string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}))
	if f.reply != nil {
		f.reply(w, certPEM)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Write([]byte(strings.Repeat(" ", f.pad)))
	json.NewEncoder(w).Encode(map[string]any{"client": map[string]any{"id": len(f.keys), "name": "laptop", "pin": "sha256:x"},
		"certificate": certPEM, "not_after": 1})
}

func (f *fakeServer) text(n int) string {
	return pairingText(pairing{URL: f.srv.URL, Pin: pinOf(f.mine.Leaf), Token: fmt.Sprintf("%016x.%s", n, goodSecret), Expires: time.Now().Add(time.Hour).Unix()})
}

func (f *fakeServer) seen() (tokens, keys []string, calls int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.tokens...), append([]string(nil), f.keys...), f.calls
}

var overrideNames = []string{"MCM_SERVER_FILE", "MCM_SERVER_URL", "MCM_SERVER_PIN", "MCM_MCP_TOKEN", "MCM_MCP_URL",
	"CLAUDE_PLUGIN_OPTION_SERVER_FILE", "CLAUDE_PLUGIN_OPTION_SERVER_URL", "CLAUDE_PLUGIN_OPTION_SERVER_PIN",
	"CLAUDE_PLUGIN_OPTION_MCP_TOKEN", "CLAUDE_PLUGIN_OPTION_MCP_URL"}

// scratchHome gives the test a user of its own: the config directory, and so the pairing, is under the test's directory.
func scratchHome(t *testing.T) string {
	t.Helper()
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(root, ".config"))
	t.Setenv("APPDATA", filepath.Join(root, "AppData"))
	for _, name := range overrideNames {
		t.Setenv(name, "")
	}
	dir, err := os.UserConfigDir()
	if err != nil {
		t.Fatal(err)
	}
	forgetNative()
	t.Cleanup(forgetNative)
	return filepath.Join(dir, "mcm-hook")
}

func always() pairOpts { return pairOpts{replace: true} }

func kept(t *testing.T, home string) map[string]string {
	t.Helper()
	out := map[string]string{}
	filepath.Walk(home, func(path string, info os.FileInfo, err error) error {
		if err == nil && !info.IsDir() && info.Name() != "pair.lock" {
			raw, _ := os.ReadFile(path)
			rel, _ := filepath.Rel(home, path)
			out[filepath.ToSlash(rel)] = string(raw)
		}
		return nil
	})
	return out
}

func same(a, b map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if b[k] != v {
			return false
		}
	}
	return true
}

// works says whether the settings on disk reach the server as an accepted client.
func works(t *testing.T) (serverConf, bool) {
	t.Helper()
	conf, err := serverSettings()
	if err != nil {
		return conf, false
	}
	up, err := newUpstream(conf, 10*time.Second)
	if err != nil {
		return conf, false
	}
	defer up.client.CloseIdleConnections()
	_, err = up.describe(context.Background())
	return conf, err == nil
}

func TestEnrollReadsAPairingStringAndRefusesAnythingElse(t *testing.T) {
	want := pairing{URL: "https://kb.example:8443", Pin: "sha256:" + strings.Repeat("ab", 32), Token: "0011223344556677." + goodSecret, Expires: 1800000000}
	if got, err := parsePairing("  " + pairingText(want) + "==\r\n"); err != nil || got != want {
		t.Fatalf("got %+v, %v", got, err)
	}
	with := func(change func(*pairing)) string {
		p := want
		change(&p)
		return pairingText(p)
	}
	raw, _ := json.Marshal(want)
	extra := strings.Replace(string(raw), "{", `{"more":1,`, 1)
	bad := map[string]string{
		"nothing":                "",
		"another version":        "mcm-pair-v2." + strings.TrimPrefix(pairingText(want), pairPrefix),
		"no body":                pairPrefix,
		"not base64":             pairPrefix + "!!!" + goodSecret,
		"standard base64":        pairPrefix + base64.StdEncoding.EncodeToString(raw) + "+/",
		"trailing junk":          pairingText(want) + ".more",
		"a second line":          pairingText(want) + "\n" + pairingText(want),
		"two objects":            pairPrefix + base64.RawURLEncoding.EncodeToString(append(raw, raw...)),
		"an array":               pairPrefix + base64.RawURLEncoding.EncodeToString([]byte("[1]")),
		"a member not known":     pairPrefix + base64.RawURLEncoding.EncodeToString([]byte(extra)),
		"oversize":               pairPrefix + base64.RawURLEncoding.EncodeToString(append([]byte(strings.Repeat(" ", pairMax)), raw...)),
		"plain http":             with(func(p *pairing) { p.URL = "http://kb.example:8080" }),
		"plain http, loopback":   with(func(p *pairing) { p.URL = "http://127.0.0.1:8080" }),
		"a path":                 with(func(p *pairing) { p.URL = "https://kb.example:8443/x" }),
		"a trailing slash":       with(func(p *pairing) { p.URL = "https://kb.example:8443/" }),
		"a user name":            with(func(p *pairing) { p.URL = "https://u:p@kb.example:8443" }),
		"a query":                with(func(p *pairing) { p.URL = "https://kb.example:8443?x=1" }),
		"a short pin":            with(func(p *pairing) { p.Pin = "sha256:abcd" }),
		"an upper case pin":      with(func(p *pairing) { p.Pin = "sha256:" + strings.Repeat("AB", 32) }),
		"a token with no dot":    with(func(p *pairing) { p.Token = "0011223344556677" + goodSecret }),
		"a token with a newline": with(func(p *pairing) { p.Token += "\nX-Injected: 1" }),
		"no expiry":              with(func(p *pairing) { p.Expires = 0 }),
	}
	for name, text := range bad {
		_, err := parsePairing(text)
		if err == nil {
			t.Errorf("%s was read as a pairing string", name)
			continue
		}
		if len(text) > 20 && (strings.Contains(err.Error(), text[len(pairPrefix):len(pairPrefix)+8]) || strings.Contains(err.Error(), goodSecret)) {
			t.Errorf("%s: the refusal repeats what it was given: %v", name, err)
		}
	}
}

func TestPairingWritesWhatTheRestOfTheBinaryReads(t *testing.T) {
	home := scratchHome(t)
	t.Setenv("MCM_MCP_TOKEN", "bearer-that-must-not-go-to-enroll")
	f := newFake(t)
	conf, err := doPair(f.text(1), pairOpts{})
	if err != nil {
		t.Fatal(err)
	}
	if conf.URL != f.srv.URL || conf.Name != "laptop" {
		t.Fatalf("paired as %+v", conf)
	}
	read, ok := works(t)
	if !ok || read != conf {
		t.Fatalf("the settings on disk do not work or differ: %+v against %+v", read, conf)
	}
	tokens, keys, calls := f.seen()
	if len(tokens) != 1 || len(keys) != 1 || calls < 2 {
		t.Fatalf("%d enrollments, %d keys, %d calls; wanted 1, 1 and the call that proves the link", len(tokens), len(keys), calls)
	}
	if f.auth[0] != "" {
		t.Fatalf("a bearer token was sent with the pairing request")
	}
	files := kept(t, home)
	if len(files) != 3 {
		t.Fatalf("files kept: %v", namesOf(files))
	}
	for name, body := range files {
		if strings.Contains(body, goodSecret) || strings.Contains(body, tokens[0]) {
			t.Fatalf("%s holds the token", name)
		}
		if strings.Contains(body, "PRIVATE KEY") != strings.HasSuffix(name, "client.key") {
			t.Fatalf("%s: a private key is in the wrong file", name)
		}
	}
	if runtime.GOOS != "windows" {
		for _, path := range []string{conf.Client, filepath.Join(conf.Client, "client.key")} {
			if info, _ := os.Stat(path); info.Mode().Perm()&0o077 != 0 {
				t.Fatalf("%s is open to others: %v", path, info.Mode().Perm())
			}
		}
	}
}

func namesOf(m map[string]string) []string {
	var out []string
	for k := range m {
		out = append(out, k)
	}
	return out
}

// A server holding another key gets a handshake and not one byte after it, and nothing is kept.
func TestPairingSendsNoTokenToAnotherKey(t *testing.T) {
	home := scratchHome(t)
	theirs, expected := selfSigned(t), selfSigned(t)
	ln, err := tls.Listen("tcp", "127.0.0.1:0", &tls.Config{Certificates: []tls.Certificate{theirs}, MinVersion: tls.VersionTLS13})
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	var got, conns atomic.Int64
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
	p := pairing{URL: "https://" + ln.Addr().String(), Pin: pinOf(expected.Leaf), Token: "0011223344556677." + goodSecret, Expires: time.Now().Add(time.Hour).Unix()}
	_, err = doPair(pairingText(p), always())
	if err == nil || !strings.Contains(err.Error(), errPin.Error()) || !strings.Contains(err.Error(), "Nothing was sent") {
		t.Fatalf("another key was not refused by name: %v", err)
	}
	if strings.Contains(err.Error(), goodSecret) {
		t.Fatalf("the refusal repeats the token")
	}
	<-done
	if conns.Load() != 1 || got.Load() != 0 {
		t.Fatalf("%d connections, %d bytes after the handshake; wanted 1 and 0", conns.Load(), got.Load())
	}
	if files := kept(t, home); len(files) != 0 {
		t.Fatalf("a refused pairing left files: %v", namesOf(files))
	}
	p.Pin = pinOf(theirs.Leaf)
	doPair(pairingText(p), always())
	<-done
	if got.Load() == 0 {
		t.Fatalf("control failed: the listener counts no bytes even under the right pin")
	}
}

// An event's call is under the same pin: a server with another key gets no byte of it.
func TestAnEventSendsNothingToAnotherKey(t *testing.T) {
	home := scratchHome(t)
	theirs, expected := selfSigned(t), selfSigned(t)
	var served atomic.Int64
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.ReadAll(r.Body)
		served.Add(1)
		w.Header().Set(resultHeader, "text")
		w.Write([]byte(`{"text":"served"}`))
	}))
	srv.TLS = &tls.Config{Certificates: []tls.Certificate{theirs}, MinVersion: tls.VersionTLS13}
	srv.StartTLS()
	defer srv.Close()
	write := func(pin string) {
		os.MkdirAll(home, 0o700)
		raw, _ := json.Marshal(map[string]string{"url": srv.URL, "pin": pin})
		os.WriteFile(filepath.Join(home, "server.json"), raw, 0o600)
		forgetNative()
	}
	write(pinOf(expected.Leaf))
	url, headers := mcpEndpoint(t.TempDir())
	if url != nativeURL {
		t.Fatalf("with a settings file the event client is %q", url)
	}
	if _, err := callTools(url, headers, []toolCall{{"search", map[string]any{"query": "x"}}}, 5*time.Second); err == nil {
		t.Fatalf("a call under the wrong pin was answered")
	}
	if served.Load() != 0 {
		t.Fatalf("the server with another key was sent %d requests", served.Load())
	}
	write(pinOf(theirs.Leaf))
	out, err := callTools(url, headers, []toolCall{{"search", map[string]any{"query": "x"}}}, 5*time.Second)
	if err != nil || out[0] != "served" || served.Load() != 1 {
		t.Fatalf("control failed: under the right pin got %v, %v, %d requests", out, err, served.Load())
	}
}

func TestAnEventUsesThePairingAndNeverTheMCPAddress(t *testing.T) {
	scratchHome(t)
	var old atomic.Int64
	mcp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { old.Add(1) }))
	defer mcp.Close()
	t.Setenv("MCM_MCP_URL", mcp.URL)
	cwd := t.TempDir()
	if url, _ := mcpEndpoint(cwd); url != mcp.URL {
		t.Fatalf("with no pairing the event client is %q, not the MCP address", url)
	}
	f := newFake(t)
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	forgetNative()
	url, headers := mcpEndpoint(cwd)
	out, err := callTools(url, headers, []toolCall{{"search", map[string]any{"query": "x"}}, {"list_triggers", nil}}, 5*time.Second)
	if err != nil || len(out) != 2 || out[0] != "served search" || out[1] != "served list_triggers" {
		t.Fatalf("over the pairing: %v, %v", out, err)
	}
	f.mu.Lock()
	f.revoked = true
	f.mu.Unlock()
	if _, err := callTools(url, headers, []toolCall{{"search", map[string]any{"query": "x"}}}, 5*time.Second); err == nil {
		t.Fatalf("a revoked client's event call was answered")
	}
	if old.Load() != 0 {
		t.Fatalf("the MCP address was called %d times with a pairing in place", old.Load())
	}
}

func TestPairingDoesNotFollowARedirect(t *testing.T) {
	home := scratchHome(t)
	f, other := newFake(t), newFake(t)
	f.redirect = other.srv.URL + "/api/v1/enroll"
	_, err := doPair(f.text(1), always())
	if err == nil || !strings.Contains(err.Error(), "redirect") {
		t.Fatalf("a redirect was not refused by name: %v", err)
	}
	if tokens, _, calls := other.seen(); len(tokens) != 0 || calls != 0 {
		t.Fatalf("the server the redirect named was sent %d tokens and %d calls", len(tokens), calls)
	}
	if files := kept(t, home); len(files) != 0 {
		t.Fatalf("a refused pairing left files: %v", namesOf(files))
	}
}

func TestARefusedOrSpentStringChangesNothing(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	before := kept(t, home)
	expired := pairingText(pairing{URL: f.srv.URL, Pin: pinOf(f.mine.Leaf), Token: "0011223344556677." + goodSecret, Expires: time.Now().Add(-time.Second).Unix()})
	sent, _, _ := f.seen()
	if _, err := doPair(expired, always()); err == nil || !strings.Contains(err.Error(), "run out") {
		t.Fatalf("a string past its time: %v", err)
	}
	if now, _, _ := f.seen(); len(now) != len(sent) {
		t.Fatalf("a string past its time was sent to the server")
	}
	f.refuse = 403
	if _, err := doPair(f.text(2), always()); err == nil || !strings.Contains(err.Error(), "already used") {
		t.Fatalf("a string the server refused: %v", err)
	}
	if _, err := doPair("mcm-pair-v1.nonsense", always()); err == nil || !strings.Contains(err.Error(), "not a pairing string") {
		t.Fatalf("a malformed string: %v", err)
	}
	f.refuse = 0
	if _, err := doPair(f.text(3), pairOpts{}); err == nil || !strings.Contains(err.Error(), "already paired") {
		t.Fatalf("pairing over a pairing with no leave to: %v", err)
	}
	if _, err := doPair(f.text(3), pairOpts{ask: func(serverConf) bool { return false }}); err == nil {
		t.Fatalf("pairing went on after the answer no")
	}
	if now, _, _ := f.seen(); len(now) != len(sent)+1 {
		t.Fatalf("a string was spent before the user agreed to replace the pairing")
	}
	if after := kept(t, home); !same(before, after) {
		t.Fatalf("the old pairing was touched: %v became %v", namesOf(before), namesOf(after))
	}
	if _, ok := works(t); !ok {
		t.Fatalf("the old pairing stopped working")
	}
	asked := false
	if _, err := doPair(f.text(3), pairOpts{ask: func(old serverConf) bool { asked = old.URL == f.srv.URL; return true }}); err != nil || !asked {
		t.Fatalf("pairing after the answer yes: %v, asked %v", err, asked)
	}
	if after := kept(t, home); len(after) != 3 || same(before, after) {
		t.Fatalf("after a second pairing: %v", namesOf(after))
	}
}

func TestAKeyTheServerKnowsIsReplacedOnceWithTheSameToken(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	f.known = 1
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	tokens, keys, _ := f.seen()
	if len(tokens) != 2 || tokens[0] != tokens[1] || len(keys) != 2 || keys[0] == keys[1] {
		t.Fatalf("after one key_known: %d requests, same token %v, new key %v", len(tokens), tokens[0] == tokens[1], keys[0] != keys[1])
	}
	if _, ok := works(t); !ok || len(kept(t, home)) != 3 {
		t.Fatalf("the pairing made on the second try does not work")
	}
	g := newFake(t)
	g.known = 5
	before := kept(t, home)
	if _, err := doPair(g.text(1), always()); err == nil {
		t.Fatalf("pairing went on after key_known twice")
	}
	if tokens, _, _ := g.seen(); len(tokens) != 2 {
		t.Fatalf("%d requests after key_known; wanted one retry and no more", len(tokens))
	}
	if !same(before, kept(t, home)) {
		t.Fatalf("a failed pairing changed the old one")
	}
}

func TestAReplyThatNeverArrivesLeavesNothingAndAFreshStringWorks(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	f.drop = true
	if _, err := doPair(f.text(1), pairOpts{}); err == nil {
		t.Fatalf("pairing reported success with no reply")
	}
	if files := kept(t, home); len(files) != 0 {
		t.Fatalf("a pairing with no reply left files: %v", namesOf(files))
	}
	f.mu.Lock()
	f.drop = false
	f.mu.Unlock()
	if _, err := doPair(f.text(2), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	_, keys, _ := f.seen()
	if len(keys) != 2 || keys[0] == keys[1] {
		t.Fatalf("the key from the lost pairing was used again")
	}
	if _, ok := works(t); !ok || len(kept(t, home)) != 3 {
		t.Fatalf("after a lost reply and a fresh string there is not one usable pairing: %v", namesOf(kept(t, home)))
	}
}

func dies(at string, text string) (died bool) {
	defer func() {
		pairStep = func(string) {}
		died = recover() != nil
	}()
	pairStep = func(step string) {
		if step == at {
			panic("the process dies at " + at)
		}
	}
	doPair(text, always())
	return false
}

func TestADeathAtAnyStepLeavesTheOldPairingOrTheNewAndNeverAMix(t *testing.T) {
	for i, at := range pairSteps {
		t.Run(at, func(t *testing.T) {
			home := scratchHome(t)
			f := newFake(t)
			if !dies(at, f.text(1)) {
				t.Fatalf("no step named %s was reached", at)
			}
			_, ok := works(t)
			_, statErr := os.Stat(filepath.Join(home, "server.json"))
			last := i == len(pairSteps)-1
			if ok != last || (statErr == nil) != last {
				t.Fatalf("on a new machine a death at %s left a working pairing: %v, a settings file: %v", at, ok, statErr == nil)
			}
			if _, err := doPair(f.text(2), always()); err != nil {
				t.Fatal(err)
			}
			old, ok := works(t)
			if !ok {
				t.Fatalf("pairing after a death at %s does not work", at)
			}
			if !dies(at, f.text(3)) {
				t.Fatalf("no step named %s was reached", at)
			}
			now, ok := works(t)
			if !ok {
				t.Fatalf("a death at %s left no working pairing", at)
			}
			if (now != old) != last {
				t.Fatalf("a death at %s: the pairing in use changed: %v, wanted %v", at, now != old, last)
			}
			if _, err := doPair(f.text(4), always()); err != nil {
				t.Fatal(err)
			}
			if files := kept(t, home); len(files) != 3 {
				t.Fatalf("what earlier deaths left was not cleared: %v", namesOf(files))
			}
		})
	}
	if len(pairSteps) < 4 {
		t.Fatalf("only %d steps are tested for a death", len(pairSteps))
	}
}

func TestTwoPairingsAtOnceOneIsRefusedAndChangesNothing(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	os.MkdirAll(home, 0o700)
	unlock, ok := tryLock(filepath.Join(home, "pair.lock"), 0)
	if !ok {
		t.Fatal("the test could not take the lock")
	}
	_, err := doPair(f.text(1), pairOpts{})
	unlock()
	if err == nil || !strings.Contains(err.Error(), "another") {
		t.Fatalf("a second pairing ran beside the first: %v", err)
	}
	if tokens, _, _ := f.seen(); len(tokens) != 0 || len(kept(t, home)) != 0 {
		t.Fatalf("the refused pairing sent or wrote something")
	}
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatalf("with the lock free: %v", err)
	}
}

func TestAKeyFileOpenedToOthersIsClosedAgainBeforeItIsUsed(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("mode bits are not the access list here; tests/test_client_pairing_445.py loosens and reads the list")
	}
	scratchHome(t)
	f := newFake(t)
	conf, err := doPair(f.text(1), pairOpts{})
	if err != nil {
		t.Fatal(err)
	}
	key := filepath.Join(conf.Client, "client.key")
	for _, path := range []string{key, conf.Client} {
		os.Chmod(path, 0o755)
		if _, ok := works(t); !ok {
			t.Fatalf("with %s loosened the pairing stopped working", path)
		}
		if info, _ := os.Stat(path); info.Mode().Perm()&0o077 != 0 {
			t.Fatalf("%s was used while open to others: %v", path, info.Mode().Perm())
		}
	}
}

func TestSettingsThatNameAClientAreHeldToThePairingsShape(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(home, "server.json")
	raw, _ := os.ReadFile(file)
	var doc map[string]string
	json.Unmarshal(raw, &doc)
	for name, change := range map[string]func(map[string]string){
		"a client outside the directory": func(d map[string]string) { d["client"] = "../../elsewhere" },
		"a client with no pin":           func(d map[string]string) { delete(d, "pin") },
		"a client on plain http":         func(d map[string]string) { d["url"] = "http://127.0.0.1:1" },
		"a client with no files":         func(d map[string]string) { d["client"] = strings.Repeat("0", 32) },
	} {
		d := map[string]string{}
		for k, v := range doc {
			d[k] = v
		}
		change(d)
		out, _ := json.Marshal(d)
		os.WriteFile(file, out, 0o600)
		if conf, ok := works(t); ok {
			t.Errorf("%s was used: %+v", name, conf)
		}
	}
	os.WriteFile(file, raw, 0o600)
	if _, ok := works(t); !ok {
		t.Fatalf("control failed: the settings as written no longer work")
	}
}

func TestTheKeyIsAP256KeyOfItsOwnEachTime(t *testing.T) {
	scratchHome(t)
	f := newFake(t)
	var seen []string
	for n := 1; n <= 3; n++ {
		conf, err := doPair(f.text(n), always())
		if err != nil {
			t.Fatal(err)
		}
		pair, err := tls.LoadX509KeyPair(filepath.Join(conf.Client, "client.crt"), filepath.Join(conf.Client, "client.key"))
		if err != nil {
			t.Fatal(err)
		}
		key, ok := pair.PrivateKey.(*ecdsa.PrivateKey)
		if !ok || key.Curve.Params().Name != "P-256" {
			t.Fatalf("the client key is not P-256")
		}
		seen = append(seen, key.D.String())
	}
	if seen[0] == seen[1] || seen[1] == seen[2] || seen[0] == seen[2] {
		t.Fatalf("a key was used for two pairings")
	}
}

func TestAPairingWhoseFirstCallIsRefusedIsNotSwitchedTo(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	before := kept(t, home)
	g := newFake(t)
	g.revoked = true
	if _, err := doPair(g.text(1), always()); err == nil || !strings.Contains(err.Error(), "old pairing") {
		t.Fatalf("a pairing that could not make its first call: %v", err)
	}
	if !same(before, kept(t, home)) {
		t.Fatalf("the old pairing was replaced by one that does not work")
	}
	if conf, ok := works(t); !ok || conf.URL != f.srv.URL {
		t.Fatalf("the old pairing is no longer the one in use")
	}
}
