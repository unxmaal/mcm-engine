package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
)

// #455: the old address (plain HTTP to another machine) is refused behind one setting, and status says which path a machine is on.

func TestTheSettingIsOffByDefaultAndFailsClosedOnAnOddValue(t *testing.T) {
	scratchHome(t)
	t.Setenv("MCM_PAIRED_ONLY", "")
	if pairedOnly() != pairedOnlyDefault {
		t.Fatalf("unset, the setting is %v and the default %v", pairedOnly(), pairedOnlyDefault)
	}
	for raw, want := range map[string]bool{"1": true, "true": true, "on": true, "yes": true, "0": false, "false": false, "off": false, "no": false, "maybe": true} {
		t.Setenv("MCM_PAIRED_ONLY", raw)
		if pairedOnly() != want {
			t.Errorf("MCM_PAIRED_ONLY=%s reads as %v", raw, pairedOnly())
		}
	}
}

func TestPlainHTTPToAnotherMachineIsTheOldAddress(t *testing.T) {
	for addr, want := range map[string]bool{
		"http://192.0.2.7:8080/mcp": true, "http://kb.example:8080/mcp": true, "http://127.0.0.1:8080/mcp": false,
		"http://localhost:8080/sse": false, "http://[::1]:8080/mcp": false, "https://kb.example/mcp": false,
		"": false, "not an address": false,
	} {
		if beyondPlain(addr) != want {
			t.Errorf("%q: beyondPlain is %v", addr, !want)
		}
	}
}

func TestWithTheSettingOnAnEventDoesNotCallTheOldAddressAndSaysHowToPair(t *testing.T) {
	scratchHome(t)
	var calls atomic.Int64
	old := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }))
	defer old.Close()
	far := "http://192.0.2.7:8080/mcp"
	cwd := t.TempDir()

	t.Setenv("MCM_PAIRED_ONLY", "0")
	t.Setenv("MCM_MCP_URL", far)
	if url, _ := mcpEndpoint(cwd); url != far {
		t.Fatalf("with the setting off the old address is still used; got %q", url)
	}
	t.Setenv("MCM_PAIRED_ONLY", "1")
	said := stderrOf(t, func() {
		if url, headers := mcpEndpoint(cwd); url != "" || len(headers) != 0 {
			t.Fatalf("with the setting on the event client is %q", url)
		}
		mcpEndpoint(cwd)
	})
	if strings.Count(said, "mcm-hook pair") != 1 || !strings.Contains(said, "MCM_PAIRED_ONLY") || !strings.Contains(said, "Nothing was sent") {
		t.Fatalf("said once how to pair: %q", said)
	}
	if strings.Contains(said, "192.0.2.7") && !strings.Contains(said, "http://192.0.2.7:8080") {
		t.Fatalf("the address is named as it was set: %q", said)
	}
	t.Setenv("MCM_MCP_URL", old.URL)
	forgetNative()
	if url, _ := mcpEndpoint(cwd); url != old.URL {
		t.Fatalf("plain HTTP on this machine is still served with the setting on; got %q", url)
	}
	if calls.Load() != 0 {
		t.Fatal("a test server was called")
	}
}

func TestWithTheSettingOnAPairedClientIsUnaffected(t *testing.T) {
	scratchHome(t)
	f := newFake(t)
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	forgetNative()
	t.Setenv("MCM_PAIRED_ONLY", "1")
	t.Setenv("MCM_MCP_URL", "http://192.0.2.7:8080/mcp")
	if url, _ := mcpEndpoint(t.TempDir()); url != nativeURL {
		t.Fatalf("a paired client's events go to %q", url)
	}
	if _, ok := works(t); !ok {
		t.Fatal("the pairing stopped working with the setting on")
	}
}

func inDir(t *testing.T) string {
	t.Helper()
	was, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	if err := os.Chdir(dir); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.Chdir(was) })
	t.Setenv("CLAUDE_PROJECT_DIR", "")
	return dir
}

func startIdle(t *testing.T, idle string) *host {
	t.Helper()
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	h := &host{t: t, in: inW, out: bufio.NewReaderSize(outR, 1<<20), done: make(chan struct{})}
	go func() {
		serveWith(context.Background(), inR, &adapter{idle: idle, out: outW, log: io.Discard})
		outW.Close()
		close(h.done)
	}()
	t.Cleanup(func() {
		inW.Close()
		<-h.done
	})
	return h
}

func stderrOf(t *testing.T, fn func()) string {
	t.Helper()
	old := os.Stderr
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stderr = w
	done := make(chan string)
	go func() {
		var buf bytes.Buffer
		buf.ReadFrom(r)
		done <- buf.String()
	}()
	fn()
	w.Close()
	os.Stderr = old
	return <-done
}

func statusOf(t *testing.T, args ...string) (int, string) {
	t.Helper()
	var out bytes.Buffer
	code := statusTo(&out, args)
	return code, out.String()
}

func statusJSON(t *testing.T) (int, map[string]any) {
	t.Helper()
	code, text := statusOf(t, "--json")
	var said map[string]any
	if err := json.Unmarshal([]byte(text), &said); err != nil {
		t.Fatalf("status --json is not JSON: %q", text)
	}
	return code, said
}

var jargon = regexp.MustCompile(`(?i)\b(TLS|mTLS|SSL|SPKI|X\.?509|certificates?|CSR|handshake|cipher|PKI)\b`)

func TestStatusSaysWhichPathThisMachineIsOnAndTheNextStep(t *testing.T) {
	scratchHome(t)
	cwd := inDir(t)

	code, said := statusJSON(t)
	if code != 1 || said["path"] != "none" || !strings.Contains(said["next"].(string), "mcm-hook pair") {
		t.Fatalf("with nothing set: %d %v", code, said)
	}

	os.WriteFile(filepath.Join(cwd, ".mcp.json"), []byte(`{"mcpServers":{"knowledge":{"type":"http","url":"http://192.0.2.7:8080/mcp"}}}`), 0o644)
	code, said = statusJSON(t)
	if code != 1 || said["path"] != "old_address" || said["server"] != "http://192.0.2.7:8080/mcp" || said["source"] != ".mcp.json" {
		t.Fatalf("with the old address in .mcp.json: %d %v", code, said)
	}
	_, text := statusOf(t)
	for _, want := range []string{"old address", "http://192.0.2.7:8080/mcp", ".mcp.json", "6.0.0", "Next step: ", "mcm-engine pair", "mcm-hook pair"} {
		if !strings.Contains(text, want) {
			t.Errorf("status on the old address does not say %q:\n%s", want, text)
		}
	}
	if m := jargon.FindString(text); m != "" {
		t.Errorf("status uses the word %q:\n%s", m, text)
	}

	f := newFake(t)
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	forgetNative()
	code, said = statusJSON(t)
	if code != 0 || said["path"] != "paired" || said["accepted"] != true {
		t.Fatalf("after pairing: %d %v", code, said)
	}
	if next := said["next"].(string); !strings.Contains(next, ".mcp.json") || !strings.Contains(next, `"args": ["mcp"]`) {
		t.Fatalf("a paired machine that still names the old address is told to take it out: %q", next)
	}
	os.Remove(filepath.Join(cwd, ".mcp.json"))
	code, said = statusJSON(t)
	if code != 0 || !strings.HasPrefix(said["next"].(string), "nothing") {
		t.Fatalf("paired and nothing left over: %d %v", code, said)
	}
	_, text = statusOf(t)
	if !strings.Contains(text, "this client: paired as") || !strings.Contains(text, "Next step: nothing") {
		t.Fatalf("the lines a paired machine had before are kept:\n%s", text)
	}
	if m := jargon.FindString(text); m != "" {
		t.Errorf("status uses the word %q:\n%s", m, text)
	}
}

func TestStatusNamesTheSettingAndItsDefault(t *testing.T) {
	scratchHome(t)
	inDir(t)
	t.Setenv("MCM_PAIRED_ONLY", "1")
	_, said := statusJSON(t)
	if said["paired_only"] != true || said["paired_only_default"] != pairedOnlyDefault {
		t.Fatalf("%v", said)
	}
	t.Setenv("MCM_MCP_URL", "http://192.0.2.7:8080/mcp")
	_, text := statusOf(t)
	if !strings.Contains(text, "refused") || !strings.Contains(text, "MCM_PAIRED_ONLY") {
		t.Fatalf("with the setting on, status says the old address is refused:\n%s", text)
	}
}

func TestThePluginsServerHasNoToolsUntilTheMachineIsPairedAndSaysHowToPair(t *testing.T) {
	scratchHome(t)
	was := pluginMode
	defer func() { pluginMode = was }()

	pluginMode = true
	up, broken, idle := mcpSetup()
	if up != nil || broken != nil || !strings.Contains(idle, "mcm-engine pair") || !strings.Contains(idle, " pair`") {
		t.Fatalf("an unpaired plugin: %v %v %q", up, broken, idle)
	}
	h := startIdle(t, idle)
	first := h.init()
	result := first["result"].(map[string]any)
	if !strings.Contains(result["instructions"].(string), "not paired") {
		t.Fatalf("the agent is told why there are no tools: %v", result)
	}
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/list"}`)
	if tools := h.read()["result"].(map[string]any)["tools"].([]any); len(tools) != 0 {
		t.Fatalf("an unpaired plugin lists %d tools", len(tools))
	}
	h.send(`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search","arguments":{}}}`)
	if text, isErr := toolText(t, h.read()); !isErr || !strings.Contains(text, "not paired") {
		t.Fatalf("a call on an unpaired plugin: %q %v", text, isErr)
	}

	pluginMode = false
	if _, broken, idle := mcpSetup(); broken == nil || idle != "" {
		t.Fatalf("outside a plugin, `mcm-hook mcp` with no server is an error as before: %v %q", broken, idle)
	}

	pluginMode = true
	f := newFake(t)
	if _, err := doPair(f.text(1), pairOpts{}); err != nil {
		t.Fatal(err)
	}
	forgetNative()
	up, broken, idle = mcpSetup()
	if up == nil || broken != nil || idle != "" {
		t.Fatalf("a paired plugin relays: %v %v %q", up, broken, idle)
	}
	up.client.CloseIdleConnections()
}

func TestAPluginWithABrokenPairingIsAnErrorNotAnEmptyServer(t *testing.T) {
	home := scratchHome(t)
	was := pluginMode
	defer func() { pluginMode = was }()
	pluginMode = true
	os.MkdirAll(home, 0o700)
	os.WriteFile(filepath.Join(home, "server.json"), []byte("{not json"), 0o600)
	if _, broken, idle := mcpSetup(); broken == nil || idle != "" {
		t.Fatalf("a settings file that cannot be read: %v %q", broken, idle)
	}
}
