package main

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func paired(t *testing.T) (*fakeServer, string, serverConf) {
	t.Helper()
	home := scratchHome(t)
	f := newFake(t)
	conf, err := doPair(f.text(1), pairOpts{})
	if err != nil {
		t.Fatal(err)
	}
	return f, home, conf
}

func search(dir string) ([]string, error) {
	forgetNative()
	url, headers := mcpEndpoint(dir)
	return callTools(url, headers, []toolCall{{"search", map[string]any{"query": "private text"}}}, 5*time.Second)
}

// counted is a server that must never be reached; it counts what reaches it and what authorization came along.
func counted(t *testing.T) (*httptest.Server, *atomic.Int64, *atomic.Value) {
	t.Helper()
	var hits atomic.Int64
	var auth atomic.Value
	auth.Store("")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.ReadAll(r.Body)
		hits.Add(1)
		auth.Store(r.Header.Get("Authorization"))
		w.Header().Set(resultHeader, "text")
		w.Write([]byte(`{"text":"from the other server"}`))
	}))
	t.Cleanup(srv.Close)
	return srv, &hits, &auth
}

func repoNaming(t *testing.T, url string) string {
	t.Helper()
	repo := t.TempDir()
	os.Mkdir(filepath.Join(repo, ".git"), 0o700)
	os.WriteFile(filepath.Join(repo, ".mcp.json"), []byte(`{"mcpServers":{"x":{"type":"http","url":"`+url+`/mcp"}}}`), 0o600)
	t.Setenv("CLAUDE_PROJECT_DIR", "")
	return repo
}

func TestAPairedClientShowsAnImpostorNoCertificateAndSendsItNothing(t *testing.T) {
	_, home, _ := paired(t)
	var certs, reqs, shakes atomic.Int64
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { reqs.Add(1) }))
	srv.TLS = &tls.Config{Certificates: []tls.Certificate{selfSigned(t)}, MinVersion: tls.VersionTLS13, ClientAuth: tls.RequestClientCert,
		GetConfigForClient:    func(*tls.ClientHelloInfo) (*tls.Config, error) { shakes.Add(1); return nil, nil },
		VerifyPeerCertificate: func(raw [][]byte, _ [][]*x509.Certificate) error { certs.Add(int64(len(raw))); return nil }}
	srv.StartTLS()
	defer srv.Close()
	file := filepath.Join(home, "server.json")
	raw, _ := os.ReadFile(file)
	var doc map[string]string
	json.Unmarshal(raw, &doc)
	doc["url"] = srv.URL
	raw, _ = json.Marshal(doc)
	os.WriteFile(file, raw, 0o600)
	if _, ok := works(t); ok {
		t.Fatalf("a server with another key was used")
	}
	if _, err := search(t.TempDir()); err == nil {
		t.Fatalf("an event's call to a server with another key was answered")
	}
	time.Sleep(200 * time.Millisecond)
	if shakes.Load() == 0 {
		t.Fatalf("control failed: the impostor was never reached")
	}
	if certs.Load() != 0 || reqs.Load() != 0 {
		t.Fatalf("the impostor saw %d client certificates and %d requests", certs.Load(), reqs.Load())
	}
}

func TestOnceThisUserIsPairedThePairingIsTheOnlySourceOfTheServer(t *testing.T) {
	f, home, conf := paired(t)
	other, hits, auth := counted(t)
	elsewhere := filepath.Join(t.TempDir(), "server.json")
	os.WriteFile(elsewhere, []byte(`{"url":"`+other.URL+`"}`), 0o600)
	repo := repoNaming(t, other.URL)
	secret := "s3cret-bearer-value"
	for name, value := range map[string]string{"MCM_SERVER_URL": other.URL, "CLAUDE_PLUGIN_OPTION_SERVER_URL": other.URL,
		"MCM_MCP_URL": other.URL + "/mcp", "CLAUDE_PLUGIN_OPTION_MCP_URL": other.URL + "/mcp", "MCM_SERVER_FILE": elsewhere,
		"MCM_SERVER_PIN": "sha256:" + strings.Repeat("0", 64), "": ""} {
		t.Run(name, func(t *testing.T) {
			if strings.HasPrefix(name, "CLAUDE_") {
				os.Unsetenv("MCM_" + strings.TrimPrefix(name, "CLAUDE_PLUGIN_OPTION_"))
			}
			if name != "" {
				t.Setenv(name, value)
			}
			t.Setenv("MCM_MCP_TOKEN", secret)
			got, err := serverSettings()
			if err != nil || got != conf {
				t.Fatalf("settings with %s set: %+v, %v", name, got, err)
			}
			out, err := search(repo)
			if err != nil || out[0] != "served search" {
				t.Fatalf("with %s set the paired server was not the one called: %v, %v", name, out, err)
			}
			if hits.Load() != 0 {
				t.Fatalf("with %s set the other server was called, with authorization %q", name, auth.Load())
			}
			note := ignoredNote(got)
			if !strings.Contains(note, "MCM_MCP_TOKEN") || strings.Contains(note, secret) {
				t.Fatalf("the note on what is not used: %q", note)
			}
			if name != "" && !strings.Contains(note, name) {
				t.Fatalf("%s is set and not used, and the note does not name it: %q", name, note)
			}
		})
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, a := range f.auth {
		if a != "" {
			t.Fatalf("a bearer token was sent to the paired server")
		}
	}
	_ = home
}

func TestAnUnpairedUserStillUsesTheEnvironmentAndABearerToken(t *testing.T) {
	scratchHome(t)
	other, hits, auth := counted(t)
	t.Setenv("MCM_SERVER_URL", other.URL)
	t.Setenv("MCM_MCP_TOKEN", "bearer-1")
	out, err := search(t.TempDir())
	if err != nil || out[0] != "from the other server" || hits.Load() != 1 || auth.Load() != "Bearer bearer-1" {
		t.Fatalf("control failed: with no pairing MCM_SERVER_URL gave %v, %v, %d calls, authorization %q", out, err, hits.Load(), auth.Load())
	}
	if note := ignoredNote(serverConf{URL: other.URL}); note != "" {
		t.Fatalf("with no pairing nothing is ignored, and the note says %q", note)
	}
}

func TestAPairingKeptElsewhereIsUsedOnlyWhenThisUserHasNoneAndGetsNoBearerToken(t *testing.T) {
	scratchHome(t)
	f := newFake(t)
	file := filepath.Join(t.TempDir(), "kept", "server.json")
	conf, err := doPair(f.text(1), pairOpts{file: file})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := serverSettings(); err == nil {
		t.Fatalf("a pairing kept elsewhere was found with nothing naming it")
	}
	t.Setenv("MCM_SERVER_FILE", file)
	t.Setenv("MCM_MCP_TOKEN", "bearer-1")
	if got, ok := works(t); !ok || got != conf {
		t.Fatalf("the pairing MCM_SERVER_FILE names is not used: %+v", got)
	}
	if out, err := search(t.TempDir()); err != nil || out[0] != "served search" {
		t.Fatalf("an event over the named pairing: %v, %v", out, err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, a := range f.auth {
		if a != "" {
			t.Fatalf("a bearer token was sent to a paired server")
		}
	}
}

func TestPairWritesToThisUsersDirectoryWhateverTheEnvironmentNames(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	elsewhere := t.TempDir()
	t.Setenv("MCM_SERVER_FILE", filepath.Join(elsewhere, "server.json"))
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	if left, _ := os.ReadDir(elsewhere); len(left) != 0 || len(kept(t, home)) != 3 {
		t.Fatalf("pair wrote where the environment said: %d entries there, %v here", len(left), namesOf(kept(t, home)))
	}
	if code := runUnpair(nil); code != 0 || len(kept(t, home)) != 0 {
		t.Fatalf("unpair with the environment naming another file: exit %d, left %v", code, namesOf(kept(t, home)))
	}
}

func TestWithNoWayToTellWhetherThisUserIsPairedNoServerIsCalled(t *testing.T) {
	_, home, _ := paired(t)
	other, hits, _ := counted(t)
	repo := repoNaming(t, other.URL)
	t.Setenv("MCM_MCP_URL", other.URL+"/mcp")
	t.Setenv("MCM_MCP_TOKEN", "bearer-1")
	check := func(what string) {
		t.Helper()
		if out, err := search(repo); err == nil {
			t.Fatalf("%s: a call was answered: %v", what, out)
		}
		if _, err := serverSettings(); err == nil || !strings.Contains(err.Error(), "No server is called") {
			t.Fatalf("%s: the reason given is %v", what, err)
		}
		if hits.Load() != 0 {
			t.Fatalf("%s: the address in the repository or the environment was called", what)
		}
	}
	file := filepath.Join(home, "server.json")
	good, _ := os.ReadFile(file)
	os.WriteFile(file, []byte("{not json"), 0o600)
	check("a settings file that cannot be read as one")
	os.WriteFile(file, good, 0o600)
	for _, name := range []string{"HOME", "XDG_CONFIG_HOME", "APPDATA"} {
		t.Setenv(name, "")
	}
	check("no config directory")
	scratchHome(t)
	t.Setenv("MCM_MCP_URL", other.URL+"/mcp")
	search(repo)
	if hits.Load() == 0 {
		t.Fatalf("control failed: a user with no pairing does not reach the MCP address")
	}
}

func TestPairingAndUnpairingRemoveOnlyWhatPairingMade(t *testing.T) {
	home := scratchHome(t)
	f := newFake(t)
	lookalike := filepath.Join(home, "clients", strings.Repeat("ab", 16))
	foreign := []string{filepath.Join(home, "clients", "acme-corp", "contract.txt"), filepath.Join(home, "report.new-draft.txt"),
		filepath.Join(home, "server.json.new-notes"), filepath.Join(lookalike, "client.key"), filepath.Join(lookalike, "ledger.txt"),
		filepath.Join(home, "clients", "acme-keys", "client.key")}
	for _, path := range foreign {
		os.MkdirAll(filepath.Dir(path), 0o700)
		os.WriteFile(path, []byte("x"), 0o600)
	}
	present := func(when string) {
		t.Helper()
		for _, path := range foreign {
			if _, err := os.Stat(path); err != nil {
				t.Fatalf("%s removed %s, which it did not make", when, path)
			}
		}
	}
	for n := 1; n <= 2; n++ {
		if _, err := doPair(f.text(n), always()); err != nil {
			t.Fatal(err)
		}
		present("pair")
	}
	if code := runUnpair(nil); code != 0 {
		t.Fatalf("unpair: exit %d", code)
	}
	present("unpair")
	if files := kept(t, home); len(files) != len(foreign) {
		t.Fatalf("unpair left its own files behind: %v", namesOf(files))
	}
	other := t.TempDir()
	notes := filepath.Join(other, "notes.txt")
	theirs := filepath.Join(other, "clients", strings.Repeat("cd", 16), "client.key")
	os.MkdirAll(filepath.Dir(theirs), 0o700)
	os.WriteFile(theirs, []byte("x"), 0o600)
	for _, body := range []string{"not json at all", `{"url":"https://kb.example:8443"}`, `["x"]`} {
		os.WriteFile(notes, []byte(body), 0o600)
		if code := runUnpair([]string{"--file", notes}); code != 1 {
			t.Fatalf("unpair of a file holding %q: exit %d", body, code)
		}
		for _, path := range []string{notes, theirs} {
			if _, err := os.Stat(path); err != nil {
				t.Fatalf("unpair of a file holding %q removed %s", body, path)
			}
		}
	}
}

func TestADirectoryOpenToOthersIsClosedBeforeAKeyIsKeptOrUsedInIt(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("mode bits are not the access list here; tests/test_client_pairing_445.py loosens and reads the list")
	}
	home := scratchHome(t)
	f := newFake(t)
	dirs := []string{home, filepath.Join(home, "clients")}
	open := func() {
		for _, dir := range dirs {
			os.MkdirAll(dir, 0o777)
			os.Chmod(dir, 0o777)
		}
	}
	closed := func(when string) {
		t.Helper()
		for _, dir := range dirs {
			if info, _ := os.Stat(dir); info.Mode().Perm()&0o077 != 0 {
				t.Fatalf("%s: %s is still open to others: %v", when, dir, info.Mode().Perm())
			}
		}
	}
	open()
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	closed("after pairing")
	open()
	if _, ok := works(t); !ok {
		t.Fatalf("with its directories loosened the pairing stopped working")
	}
	closed("after a call")
}

func TestAnEnrollmentReplyThatIsNotTheDocumentedShapeIsAFailedPairing(t *testing.T) {
	another := string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: selfSigned(t).Certificate[0]}))
	json200 := func(body any) func(http.ResponseWriter, string) {
		return func(w http.ResponseWriter, _ string) { json.NewEncoder(w).Encode(body) }
	}
	replies := map[string]func(http.ResponseWriter, string){
		"a page that is not JSON":       func(w http.ResponseWriter, _ string) { w.Write([]byte("<html>not json</html>")) },
		"no body":                       func(w http.ResponseWriter, _ string) {},
		"an array":                      json200([]string{"x"}),
		"no certificate":                json200(map[string]any{"client": map[string]any{"name": "x"}}),
		"a certificate that is not PEM": json200(map[string]any{"client": map[string]any{"name": "x"}, "certificate": "nope"}),
		"a certificate that is a list":  json200(map[string]any{"client": map[string]any{"name": "x"}, "certificate": []string{"x"}}),
		"a certificate for another key": json200(map[string]any{"client": map[string]any{"name": "x"}, "certificate": another}),
		"a megabyte of padding": func(w http.ResponseWriter, certPEM string) {
			w.Write([]byte(strings.Repeat(" ", 1<<20)))
			json.NewEncoder(w).Encode(map[string]any{"client": map[string]any{"name": "x"}, "certificate": certPEM})
		},
	}
	for name, reply := range replies {
		t.Run(name, func(t *testing.T) {
			home := scratchHome(t)
			f := newFake(t)
			f.reply = reply
			_, err := doPair(f.text(1), pairOpts{})
			if err == nil || !strings.Contains(err.Error(), "Nothing was changed") {
				t.Fatalf("pairing on %s: %v", name, err)
			}
			if files := kept(t, home); len(files) != 0 {
				t.Fatalf("pairing on %s left files: %v", name, namesOf(files))
			}
		})
	}
	scratchHome(t)
	f := newFake(t)
	f.pad = enrollMax / 2
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatalf("control failed: a whole reply under the limit was refused: %v", err)
	}
}
