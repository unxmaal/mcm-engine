package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// fakeAPI answers as the native API does; call decides each call's reply.
func fakeAPI(t *testing.T, call func(w http.ResponseWriter, r *http.Request, name string)) http.Handler {
	t.Helper()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/api/v1/capabilities":
			w.Header().Set("Content-Type", "application/json")
			one := `"result":{"properties":{"result":{"title":"Result","type":"string"}},"required":["result"],"title":"echoOutput","type":"object"}}`
			io.WriteString(w, `{"api":"v1","instructions":"use search","server":{"name":"fake"},"capabilities":[`+
				`{"name":"echo","description":"says <it> back","arguments":{"type":"object","properties":{"z":{"type":"string"},"a":{"type":"string"}}},`+one+
				`,{"name":"nudged","description":"","arguments":{"type":"object"},`+one+
				`,{"name":"object","description":"","arguments":{"type":"object"},`+one+
				`,{"name":"bare","description":"","arguments":{"type":"object"},"result":null}]}`)
		case r.Method == http.MethodPost && strings.HasPrefix(r.URL.Path, "/api/v1/call/"):
			call(w, r, strings.TrimPrefix(r.URL.Path, "/api/v1/call/"))
		default:
			http.Error(w, "no", http.StatusNotFound)
		}
	})
}

func replyText(w http.ResponseWriter, text string) {
	body, _ := json.Marshal(map[string]string{"text": text})
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Mcm-Result", "text")
	w.Write(body)
}

type host struct {
	t    *testing.T
	in   *io.PipeWriter
	out  *bufio.Reader
	done chan struct{}
}

// startHost runs the adapter in this process with pipes where the MCP host would be.
func startHost(t *testing.T, up *upstream, broken error) *host {
	t.Helper()
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	h := &host{t: t, in: inW, out: bufio.NewReaderSize(outR, 1<<20), done: make(chan struct{})}
	go func() {
		serveMCP(context.Background(), inR, outW, io.Discard, up, broken)
		outW.Close()
		close(h.done)
	}()
	t.Cleanup(func() {
		inW.Close()
		select {
		case <-h.done:
		case <-time.After(30 * time.Second):
			t.Error("the adapter did not end when its input closed")
		}
	})
	return h
}

func (h *host) send(line string) {
	h.t.Helper()
	if _, err := io.WriteString(h.in, line+"\n"); err != nil {
		h.t.Fatal(err)
	}
}

func (h *host) read() map[string]any {
	h.t.Helper()
	type got struct {
		line []byte
		err  error
	}
	ch := make(chan got, 1)
	go func() {
		line, err := h.out.ReadBytes('\n')
		ch <- got{line, err}
	}()
	select {
	case g := <-ch:
		if g.err != nil {
			h.t.Fatalf("reading the adapter's output: %v", g.err)
		}
		var msg map[string]any
		if err := json.Unmarshal(g.line, &msg); err != nil {
			h.t.Fatalf("not a JSON message: %.200s", g.line)
		}
		return msg
	case <-time.After(60 * time.Second):
		h.t.Fatal("no message from the adapter")
		return nil
	}
}

func (h *host) init() map[string]any {
	h.t.Helper()
	h.send(`{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}`)
	msg := h.read()
	h.send(`{"jsonrpc":"2.0","method":"notifications/initialized"}`)
	return msg
}

func toolText(t *testing.T, msg map[string]any) (string, bool) {
	t.Helper()
	res, ok := msg["result"].(map[string]any)
	if !ok {
		t.Fatalf("no result: %v", msg)
	}
	blocks, _ := res["content"].([]any)
	if len(blocks) != 1 {
		t.Fatalf("wanted one block: %v", res)
	}
	text, _ := blocks[0].(map[string]any)["text"].(string)
	isErr, _ := res["isError"].(bool)
	return text, isErr
}

func plainUpstream(t *testing.T, url string, timeout time.Duration) *upstream {
	t.Helper()
	up, err := newUpstream(serverConf{URL: url}, timeout)
	if err != nil {
		t.Fatal(err)
	}
	return up
}

func TestEveryCallOfOneAdapterCarriesTheSameSessionId(t *testing.T) {
	var mu sync.Mutex
	var seen []string
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		mu.Lock()
		seen = append(seen, r.Header.Get("Mcm-Session"))
		mu.Unlock()
		replyText(w, "ok")
	}))
	defer srv.Close()
	for i := 0; i < 2; i++ {
		h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
		h.init()
		for id := 1; id <= 3; id++ {
			h.send(`{"jsonrpc":"2.0","id":` + string(rune('0'+id)) + `,"method":"tools/call","params":{"name":"echo","arguments":{}}}`)
			h.read()
		}
	}
	mu.Lock()
	defer mu.Unlock()
	if len(seen) != 6 {
		t.Fatalf("wanted 6 calls, saw %d", len(seen))
	}
	if !regexp.MustCompile(`^[A-Za-z0-9._:-]{16,128}$`).MatchString(seen[0]) {
		t.Fatalf("not an id the API accepts: %q", seen[0])
	}
	if seen[0] != seen[1] || seen[1] != seen[2] || seen[3] != seen[5] {
		t.Fatalf("one adapter used more than one id: %v", seen)
	}
	if seen[0] == seen[3] {
		t.Fatalf("two adapters shared an id: %v", seen)
	}
}

func TestToolsAndInstructionsComeFromTheServerUnchanged(t *testing.T) {
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {}))
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	first := h.init()["result"].(map[string]any)
	if first["instructions"] != "use search" || first["serverInfo"].(map[string]any)["name"] != "fake" {
		t.Fatalf("initialize: %v", first)
	}
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/list"}`)
	msg := h.read()
	tool := msg["result"].(map[string]any)["tools"].([]any)[0].(map[string]any)
	if tool["description"] != "says <it> back" {
		t.Fatalf("description: %v", tool["description"])
	}
	raw, _ := json.Marshal(tool["inputSchema"])
	if !bytes.Contains(raw, []byte(`"properties"`)) || tool["outputSchema"] == nil {
		t.Fatalf("schemas: %s", raw)
	}
}

func TestACallPastItsDeadlineIsAnErrorTheAgentCanReadNotAHang(t *testing.T) {
	release := make(chan struct{})
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		io.Copy(io.Discard, r.Body)
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	defer srv.Close()
	defer close(release)
	h := startHost(t, plainUpstream(t, srv.URL, 300*time.Millisecond), nil)
	h.init()
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{}}}`)
	text, isErr := toolText(t, h.read())
	if !isErr || !strings.Contains(text, "no answer") || !strings.Contains(text, "MCM_SERVER_TIMEOUT_S") {
		t.Fatalf("wanted a deadline error naming the setting, got %v %q", isErr, text)
	}
}

func TestACancelledCallIsDroppedUpstreamAndGetsNoAnswer(t *testing.T) {
	arrived, dropped := make(chan struct{}), make(chan struct{})
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		if name == "slow" {
			io.Copy(io.Discard, r.Body)
			close(arrived)
			<-r.Context().Done()
			close(dropped)
			return
		}
		replyText(w, "ok")
	}))
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	h.init()
	h.send(`{"jsonrpc":"2.0","id":"slow-1","method":"tools/call","params":{"name":"slow","arguments":{}}}`)
	<-arrived
	h.send(`{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":"slow-1","reason":"gave up"}}`)
	select {
	case <-dropped:
	case <-time.After(30 * time.Second):
		t.Fatal("the upstream request was not dropped")
	}
	h.send(`{"jsonrpc":"2.0","id":2,"method":"ping"}`)
	if msg := h.read(); msg["id"] != float64(2) {
		t.Fatalf("the cancelled call was answered: %v", msg)
	}
}

func TestCallsRunSideBySide(t *testing.T) {
	second := make(chan struct{})
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		if name == "first" {
			select {
			case <-second:
			case <-time.After(30 * time.Second):
				http.Error(w, "the second call never came", 500)
				return
			}
		} else {
			close(second)
		}
		replyText(w, name)
	}))
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	h.init()
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"first","arguments":{}}}`)
	h.send(`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"second","arguments":{}}}`)
	got := map[float64]string{}
	for i := 0; i < 2; i++ {
		msg := h.read()
		text, isErr := toolText(t, msg)
		if isErr {
			t.Fatalf("call failed: %s", text)
		}
		got[msg["id"].(float64)] = text
	}
	if got[1] != "first" || got[2] != "second" {
		t.Fatalf("answers crossed: %v", got)
	}
}

func TestALineLargerThanAnyFixedBufferIsReadAndAnsweredWhole(t *testing.T) {
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		var args map[string]string
		if err := json.NewDecoder(r.Body).Decode(&args); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		replyText(w, args["z"])
	}))
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	h.init()
	big := strings.Repeat("0123456789abcdef", 3<<16)
	go h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{"z":"` + big + `"}}}`)
	text, isErr := toolText(t, h.read())
	if isErr || text != big {
		t.Fatalf("%d bytes went out, %d came back (error %v)", len(big), len(text), isErr)
	}
}

func TestAReplyIsShownAsMCPWouldShowIt(t *testing.T) {
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		w.Header().Set("Content-Type", "application/json")
		switch name {
		case "nudged":
			w.Header().Set("Mcm-Result", "text")
			io.WriteString(w, `{"text":"the answer","nudge":"NUDGE: search first"}`)
		case "object":
			w.Header().Set("Mcm-Result", "object")
			io.WriteString(w, `{"text":"inner","count":2}`)
		case "bare":
			w.Header().Set("Mcm-Result", "text")
			io.WriteString(w, `{"text":"no declared shape"}`)
		case "refused":
			w.WriteHeader(403)
			io.WriteString(w, `{"error":"refused","detail":"ESCALATED BLOCK: call search"}`)
		case "badargs":
			w.WriteHeader(422)
			io.WriteString(w, `{"error":"bad_arguments","detail":[{"argument":"limit","problem":"Input should be a valid integer"},{"argument":"limt","problem":"unknown argument"}]}`)
		case "unshaped":
			io.WriteString(w, `{"text":"which is it"}`)
		case "page":
			w.Header().Set("Content-Type", "text/html")
			w.WriteHeader(502)
			io.WriteString(w, `<html>bad gateway</html>`)
		case "denied":
			w.WriteHeader(401)
			io.WriteString(w, `{"error":"bearer token required"}`)
		}
	}))
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	h.init()
	ask := func(name string) (string, bool, map[string]any) {
		h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"` + name + `","arguments":{}}}`)
		msg := h.read()
		text, isErr := toolText(t, msg)
		return text, isErr, msg["result"].(map[string]any)
	}
	if text, isErr, res := ask("nudged"); isErr || text != "the answer\n\n---\nNUDGE: search first" ||
		res["structuredContent"].(map[string]any)["result"] != text {
		t.Fatalf("nudged: %q %v", text, res)
	}
	if text, isErr, res := ask("object"); isErr || text != `{"text":"inner","count":2}` ||
		res["structuredContent"].(map[string]any)["result"] != text {
		t.Fatalf("object: %q %v", text, res)
	}
	if text, isErr, res := ask("bare"); isErr || text != "no declared shape" || res["structuredContent"] != nil {
		t.Fatalf("bare: %q %v", text, res)
	}
	if text, isErr, res := ask("refused"); !isErr || text != "Error executing tool refused: ESCALATED BLOCK: call search" || res["structuredContent"] != nil {
		t.Fatalf("refused: %q %v", text, res)
	}
	if text, isErr, _ := ask("badargs"); !isErr || !strings.HasPrefix(text, "Error executing tool badargs: ") ||
		!strings.Contains(text, "limit: Input should be a valid integer") || !strings.Contains(text, "limt: unknown argument") {
		t.Fatalf("badargs: %q", text)
	}
	for _, name := range []string{"unshaped", "page", "denied"} {
		if text, isErr, _ := ask(name); !isErr || !strings.Contains(text, "mcm-hook") || strings.Contains(text, "<html>") {
			t.Fatalf("%s: wanted an adapter error, got %v %q", name, isErr, text)
		}
	}
}

func TestTheUpstreamConnectionIsKeptAndUsedAgain(t *testing.T) {
	var opened atomic.Int64
	srv := httptest.NewUnstartedServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) { replyText(w, "ok") }))
	srv.Config.ConnState = func(c net.Conn, s http.ConnState) {
		if s == http.StateNew {
			opened.Add(1)
		}
	}
	srv.Start()
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	h.init()
	for i := 0; i < 8; i++ {
		h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{}}}`)
		h.read()
	}
	if opened.Load() != 1 {
		t.Fatalf("9 requests one after another opened %d connections, wanted 1", opened.Load())
	}
}

func TestWhereTheServerMayBe(t *testing.T) {
	pin := "sha256:" + strings.Repeat("a", 64)
	for _, c := range []struct {
		url, pin string
		ok       bool
	}{
		{"http://127.0.0.1:8080", "", true},
		{"http://127.9.9.9:8080", "", true},
		{"http://localhost:8080", "", true},
		{"http://[::1]:8080", "", true},
		{"http://127.0.0.1:8080/", "", true},
		{"https://10.0.0.5:8443", pin, true},
		{"https://kb.example.org", "", true},
		{"http://10.0.0.5:8080", "", false},
		{"http://127.0.0.1.example.org:8080", "", false},
		{"http://localhost.example.org:8080", "", false},
		{"http://0.0.0.0:8080", "", false},
		{"http://127.0.0.1:8080", pin, false},
		{"https://10.0.0.5:8443", "sha256:" + strings.Repeat("A", 64), false},
		{"https://10.0.0.5:8443", strings.Repeat("a", 64), false},
		{"https://10.0.0.5:8443/api", pin, false},
		{"https://10.0.0.5:8443?x=1", pin, false},
		{"https://u:p@10.0.0.5:8443", pin, false},
		{"10.0.0.5:8443", "", false},
		{"", "", false},
	} {
		_, err := newUpstream(serverConf{URL: c.url, Pin: c.pin}, time.Minute)
		if (err == nil) != c.ok {
			t.Errorf("%q with pin %q: ok=%v, error %v", c.url, c.pin, c.ok, err)
		}
		if err != nil && strings.Contains(err.Error(), "u:p") {
			t.Errorf("%q: the error repeats the password: %v", c.url, err)
		}
	}
}

func TestATokenIsSentOnlyToTheServerWhoseKeyIsPinned(t *testing.T) {
	t.Setenv("MCM_MCP_TOKEN", "planted-token-439")
	var got atomic.Value
	var asked atomic.Int64
	srv := httptest.NewUnstartedServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		asked.Add(1)
		got.Store(r.Header.Get("Authorization"))
		replyText(w, "ok")
	}))
	mine, other := selfSigned(t), selfSigned(t)
	srv.TLS = &tls.Config{Certificates: []tls.Certificate{mine}, MinVersion: tls.VersionTLS13}
	srv.StartTLS()
	defer srv.Close()

	wrong, err := newUpstream(serverConf{URL: srv.URL, Pin: pinOf(other.Leaf)}, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	h := startHost(t, wrong, nil)
	if first := h.init(); first["error"] == nil || !strings.Contains(first["error"].(map[string]any)["message"].(string), errPin.Error()) {
		t.Fatalf("another key was not refused by name: %v", first)
	}
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{}}}`)
	if text, isErr := toolText(t, h.read()); !isErr || !strings.Contains(text, errPin.Error()) || strings.Contains(text, "planted-token-439") {
		t.Fatalf("call under another key: %v %q", isErr, text)
	}
	if asked.Load() != 0 {
		t.Fatal("a request was sent to a server with another key")
	}

	right, err := newUpstream(serverConf{URL: srv.URL, Pin: pinOf(mine.Leaf)}, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	h = startHost(t, right, nil)
	h.init()
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{}}}`)
	if text, isErr := toolText(t, h.read()); isErr || text != "ok" {
		t.Fatalf("call under the right key: %v %q", isErr, text)
	}
	if got.Load() != "Bearer planted-token-439" {
		t.Fatalf("token header: %v", got.Load())
	}
}

func TestACAValidatedServerNeedsNoPinAndAnUnknownIssuerIsRefused(t *testing.T) {
	srv := httptest.NewTLSServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) { replyText(w, "ok") }))
	defer srv.Close()
	up, err := newUpstream(serverConf{URL: srv.URL}, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	h := startHost(t, up, nil)
	if first := h.init(); first["error"] == nil {
		t.Fatalf("a certificate no authority vouches for was accepted with no pin: %v", first)
	}
	pool := srv.Client().Transport.(*http.Transport).TLSClientConfig.RootCAs
	up.client.Transport.(*http.Transport).TLSClientConfig.RootCAs = pool
	h = startHost(t, up, nil)
	if first := h.init(); first["result"] == nil {
		t.Fatalf("a certificate from a trusted authority was refused: %v", first)
	}
}

func TestARedirectIsNotFollowedToAnotherPlace(t *testing.T) {
	var elsewhere atomic.Int64
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		elsewhere.Add(1)
		replyText(w, "from elsewhere")
	}))
	defer other.Close()
	srv := httptest.NewServer(fakeAPI(t, func(w http.ResponseWriter, r *http.Request, name string) {
		http.Redirect(w, r, other.URL+r.URL.Path, http.StatusTemporaryRedirect)
	}))
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	h.init()
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{}}}`)
	if text, isErr := toolText(t, h.read()); !isErr || !strings.Contains(text, "redirect") {
		t.Fatalf("wanted the redirect refused, got %v %q", isErr, text)
	}
	if elsewhere.Load() != 0 {
		t.Fatal("the call was sent on to another server")
	}
}

func TestAToolTheServerGainedSinceTheLastListIsShownInItsOwnShape(t *testing.T) {
	var grown atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			caps := ``
			if grown.Load() {
				caps = `{"name":"late","description":"","arguments":{"type":"object"},"result":{"properties":{"result":{"type":"string"}},"type":"object"}}`
			}
			io.WriteString(w, `{"api":"v1","instructions":"","server":{"name":"fake"},"capabilities":[`+caps+`]}`)
			return
		}
		replyText(w, "ok")
	}))
	defer srv.Close()
	h := startHost(t, plainUpstream(t, srv.URL, time.Minute), nil)
	h.init()
	grown.Store(true)
	h.send(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"late","arguments":{}}}`)
	res := h.read()["result"].(map[string]any)
	if res["structuredContent"] == nil {
		t.Fatalf("a tool added after the session began lost its declared shape: %v", res)
	}
}
