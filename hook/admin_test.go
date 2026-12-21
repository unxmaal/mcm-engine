package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"
)

// adminFake stands where the server's encrypted port is: it records what reached it and answers as told.
type adminFake struct {
	srv    *httptest.Server
	mine   tls.Certificate
	mu     sync.Mutex
	seen   []string
	heads  []http.Header
	bodies []string
	certs  int
	status int
	kind   string
	body   string
	where  string
	hold   chan struct{}
}

func newAdminFake(t *testing.T) *adminFake {
	t.Helper()
	f := &adminFake{mine: selfSigned(t), status: 200, kind: "application/json", body: `{"rules":[]}`}
	f.srv = httptest.NewUnstartedServer(http.HandlerFunc(f.serve))
	f.srv.TLS = &tls.Config{Certificates: []tls.Certificate{f.mine}, ClientAuth: tls.RequestClientCert, MinVersion: tls.VersionTLS13}
	f.srv.StartTLS()
	t.Cleanup(f.srv.Close)
	return f
}

func (f *adminFake) serve(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	f.mu.Lock()
	f.seen = append(f.seen, r.Method+" "+r.URL.RequestURI())
	f.heads = append(f.heads, r.Header.Clone())
	f.bodies = append(f.bodies, string(raw))
	f.certs += len(r.TLS.PeerCertificates)
	status, kind, body, hold := f.status, f.kind, f.body, f.hold
	f.mu.Unlock()
	if hold != nil {
		select {
		case <-hold:
		case <-r.Context().Done():
		}
	}
	w.Header().Set("Content-Type", kind)
	w.Header().Set("Set-Cookie", "session=upstream-secret")
	w.Header().Set("Access-Control-Allow-Origin", "*")
	w.Header().Set("X-Upstream", "upstream-secret")
	if f.where != "" {
		w.Header().Set("Location", f.where)
	}
	w.WriteHeader(status)
	io.WriteString(w, body)
}

func (f *adminFake) asked() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.seen...)
}

func (f *adminFake) answer(status int, kind, body string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.status, f.kind, f.body = status, kind, body
}

// adminUnder starts the forwarder in front of a fake, pinned to pin, and gives the address a browser would use.
func adminUnder(t *testing.T, f *adminFake, pin string) (host string, stop func() error) {
	t.Helper()
	mine := selfSigned(t)
	conf := pinnedTLS(pin)
	conf.GetClientCertificate = func(*tls.CertificateRequestInfo) (*tls.Certificate, error) { return &mine, nil }
	up := &upstream{base: f.srv.URL, client: &http.Client{Transport: &http.Transport{TLSClientConfig: conf}, CheckRedirect: func(*http.Request, []*http.Request) error {
		return errors.New("the server answered with a redirect, which is not followed")
	}}, timeout: adminTimeout}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := ln.Addr().(*net.TCPAddr)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- serveAdmin(ctx, ln, newAdminProxy(up, "laptop", addr.IP, addr.Port)) }()
	stopped := false
	stop = func() error {
		if stopped {
			return nil
		}
		stopped = true
		cancel()
		up.client.CloseIdleConnections()
		return <-done
	}
	t.Cleanup(func() { stop() })
	return addr.String(), stop
}

type adminAsk struct {
	method, path, body, host string
	head                     map[string]string
}

// browse sends exactly these bytes' worth of request: the path is not cleaned and no header is added.
func browse(t *testing.T, host string, a adminAsk) (int, http.Header, string) {
	t.Helper()
	conn, err := net.DialTimeout("tcp", host, 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	conn.SetDeadline(time.Now().Add(20 * time.Second))
	if a.method == "" {
		a.method = "GET"
	}
	named := a.host
	if named == "" {
		named = host
	}
	if named == "-" {
		named = ""
	}
	var b bytes.Buffer
	fmt.Fprintf(&b, "%s %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n", a.method, a.path, named)
	for k, v := range a.head {
		fmt.Fprintf(&b, "%s: %s\r\n", k, v)
	}
	if a.body != "" {
		fmt.Fprintf(&b, "Content-Length: %d\r\n", len(a.body))
	}
	b.WriteString("\r\n" + a.body)
	if _, err := conn.Write(b.Bytes()); err != nil {
		t.Fatal(err)
	}
	resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatalf("%s %s: %v", a.method, a.path, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, resp.Header, string(raw)
}

func goodWrite(host string) map[string]string {
	return map[string]string{"Origin": "http://" + host, "Content-Type": "application/json", adminMark: "1"}
}

func TestAdminForwardsTheAdminPagesAndNothingElse(t *testing.T) {
	f := newAdminFake(t)
	host, _ := adminUnder(t, f, pinOf(f.mine.Leaf))
	f.answer(200, "text/html; charset=utf-8", "<html>grid</html>")
	for path, want := range map[string]string{"/": "GET /admin/", "/index.html": "GET /admin/", "/graph": "GET /admin/graph"} {
		status, head, body := browse(t, host, adminAsk{path: path})
		if status != 200 || body != "<html>grid</html>" || !strings.HasPrefix(head.Get("Content-Type"), "text/html") {
			t.Fatalf("%s: %d %q", path, status, body)
		}
		if got := f.asked(); got[len(got)-1] != want {
			t.Fatalf("%s reached the server as %q, want %q", path, got[len(got)-1], want)
		}
	}
	f.answer(200, "application/json", `{"rules":[]}`)
	if status, _, body := browse(t, host, adminAsk{path: "/api/rules?include_archived=1"}); status != 200 || body != `{"rules":[]}` {
		t.Fatalf("rules: %d %q", status, body)
	}
	if got := f.asked(); got[len(got)-1] != "GET /admin/api/rules?include_archived=1" {
		t.Fatalf("the query was not carried: %q", got[len(got)-1])
	}
	before := len(f.asked())
	for _, path := range []string{"/api/v1/capabilities", "/api/v1/call/search", "/mcp", "/admin/", "/admin/api/rules", "/healthz",
		"/api/rules/../../api/v1/capabilities", "/api/rules/..%2f..%2fmcp", "/%2e%2e/mcp", "//api/rules", "/api/rules/",
		"/api/rules/7/metadata/x", "/api/rules/x/metadata", "/api/graph/../../mcp", "/?next=/mcp", "/graph?x=1",
		"http://127.0.0.1:1/api/rules", "/api/rules;x", "/API/RULES", "/api/rules%00", "/api/%72ules", "/%67raph"} {
		for _, method := range []string{"GET", "POST"} {
			head := map[string]string{}
			if method == "POST" {
				head = goodWrite(host)
			}
			status, _, _ := browse(t, host, adminAsk{method: method, path: path, head: head, body: map[string]string{"POST": "{}"}[method]})
			if status != 404 && status != 405 && status != 400 && status != 403 {
				t.Fatalf("%s %s was answered %d", method, path, status)
			}
		}
	}
	if got := f.asked(); len(got) != before {
		t.Fatalf("a path outside the admin pages reached the server: %q", got[before:])
	}
	for _, sent := range f.asked() {
		if !strings.HasPrefix(strings.SplitN(sent, " ", 2)[1], adminPrefix+"/") {
			t.Fatalf("%q is not under %s/", sent, adminPrefix)
		}
	}
}

func TestAdminRefusesWhatAHostilePageCanSend(t *testing.T) {
	f := newAdminFake(t)
	host, _ := adminUnder(t, f, pinOf(f.mine.Leaf))
	port := host[strings.LastIndex(host, ":"):]
	write := "/api/rules/7/metadata"
	without := func(name string) map[string]string {
		head := goodWrite(host)
		delete(head, name)
		return head
	}
	with := func(name, value string) map[string]string {
		head := goodWrite(host)
		head[name] = value
		return head
	}
	cases := map[string]adminAsk{
		"a name pointed at this machine reads the rules":   {path: "/api/rules", host: "elsewhere.example" + port},
		"a name pointed at this machine reads the page":    {path: "/", host: "elsewhere.example" + port},
		"a name pointed at this machine writes":            {method: "POST", path: write, body: "{}", host: "elsewhere.example" + port, head: goodWrite("elsewhere.example" + port)},
		"another port of this machine":                     {path: "/api/rules", host: "127.0.0.1:1"},
		"no host at all":                                   {path: "/api/rules", host: "-"},
		"another site reads the rules":                     {path: "/api/rules", head: map[string]string{"Origin": "https://elsewhere.example"}},
		"another site reads the rules, by its fetch mark":  {path: "/api/rules", head: map[string]string{"Sec-Fetch-Site": "cross-site"}},
		"another port of this machine reads the rules":     {path: "/api/rules", head: map[string]string{"Sec-Fetch-Site": "same-site"}},
		"a sandboxed frame reads the rules":                {path: "/api/rules", head: map[string]string{"Origin": "null"}},
		"a form on another site writes":                    {method: "POST", path: write, body: "{}", head: map[string]string{"Origin": "https://elsewhere.example", "Content-Type": "text/plain"}},
		"another site writes with every header it can set": {method: "POST", path: write, body: "{}", head: with("Origin", "https://elsewhere.example")},
		"a write with no origin":                           {method: "POST", path: write, body: "{}", head: without("Origin")},
		"a write without the page's header":                {method: "POST", path: write, body: "{}", head: without(adminMark)},
		"a write as plain text":                            {method: "POST", path: write, body: "{}", head: with("Content-Type", "text/plain")},
		"a write as a form":                                {method: "POST", path: write, body: "a=1", head: with("Content-Type", "application/x-www-form-urlencoded")},
		"a write marked cross-site":                        {method: "POST", path: write, body: "{}", head: with("Sec-Fetch-Site", "cross-site")},
		"a write from another scheme of this address":      {method: "POST", path: write, body: "{}", head: with("Origin", "https://"+host)},
		"a write through a query":                          {method: "POST", path: write + "?importance=2", body: "{}", head: goodWrite(host)},
		"a write as GET":                                   {path: write, head: goodWrite(host)},
		"a preflight":                                      {method: "OPTIONS", path: write, head: map[string]string{"Origin": "https://elsewhere.example", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-mcm-admin, content-type"}},
		"a preflight for a read":                           {method: "OPTIONS", path: "/api/rules", head: map[string]string{"Origin": "https://elsewhere.example", "Access-Control-Request-Method": "GET"}},
		"a change by PUT":                                  {method: "PUT", path: write, body: "{}", head: goodWrite(host)},
		"a change by DELETE":                               {method: "DELETE", path: write, head: goodWrite(host)},
	}
	for name, ask := range cases {
		status, head, body := browse(t, host, ask)
		if status < 400 || status >= 500 {
			t.Errorf("%s: answered %d %q", name, status, body)
		}
		for h := range head {
			if strings.HasPrefix(strings.ToLower(h), "access-control-") {
				t.Errorf("%s: the reply carries %s", name, h)
			}
		}
	}
	if got := f.asked(); len(got) != 0 {
		t.Fatalf("a refused request reached the server: %q", got)
	}
	big := adminAsk{method: "POST", path: write, body: strings.Repeat("x", adminBodyMax+1), head: goodWrite(host)}
	if status, _, _ := browse(t, host, big); status != 413 || len(f.asked()) != 0 {
		t.Fatalf("an oversized change: %d, sent on %d times", status, len(f.asked()))
	}
}

func TestAdminSendsThePagesOwnWriteOnceWithNothingOfTheBrowsers(t *testing.T) {
	f := newAdminFake(t)
	host, _ := adminUnder(t, f, pinOf(f.mine.Leaf))
	f.answer(200, "application/json", `{"ok":true}`)
	for _, origin := range []string{"http://" + host, "http://localhost" + host[strings.LastIndex(host, ":"):]} {
		head := goodWrite(host)
		head["Origin"] = origin
		head["Cookie"] = "browser-cookie=1"
		head["Authorization"] = "Bearer browser-token"
		head["X-Forwarded-For"] = "203.0.113.9"
		head["Sec-Fetch-Site"] = "same-origin"
		named := strings.TrimPrefix(origin, "http://")
		status, _, body := browse(t, host, adminAsk{method: "POST", path: "/api/rules/7/metadata", body: `{"importance":2}`, head: head, host: named})
		if status != 200 || body != `{"ok":true}` {
			t.Fatalf("from %s: %d %q", origin, status, body)
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.seen) != 2 || f.seen[0] != "POST /admin/api/rules/7/metadata" || f.bodies[0] != `{"importance":2}` {
		t.Fatalf("the server saw %q %q", f.seen, f.bodies)
	}
	if f.certs != 2 {
		t.Fatalf("this machine's certificate was presented on %d of 2 requests", f.certs)
	}
	got := f.heads[0]
	if got.Get("Content-Type") != "application/json" || got.Get(adminMark) != "1" {
		t.Fatalf("the write lost its marks: %v", got)
	}
	for _, name := range []string{"Cookie", "Authorization", "Origin", "X-Forwarded-For", "Referer", "Mcm-Session"} {
		if got.Get(name) != "" {
			t.Fatalf("%s was passed on to the server: %q", name, got.Get(name))
		}
	}
}

func TestAdminGivesAPageNothingButThePage(t *testing.T) {
	f := newAdminFake(t)
	pin := pinOf(f.mine.Leaf)
	host, _ := adminUnder(t, f, pin)
	f.answer(200, "text/html; charset=utf-8", "<html>grid</html>")
	want := []string{"Cache-Control", "Content-Length", "Content-Security-Policy", "Content-Type", "Cross-Origin-Resource-Policy",
		"Date", "Referrer-Policy", "X-Content-Type-Options", "X-Frame-Options"}
	for _, path := range []string{"/", "/api/rules", "/nothing", "/api/v1/capabilities"} {
		status, head, body := browse(t, host, adminAsk{path: path})
		var names []string
		for name := range head {
			if name != "Connection" {
				names = append(names, name)
			}
		}
		sort.Strings(names)
		if strings.Join(names, ",") != strings.Join(want, ",") {
			t.Fatalf("%s (%d): headers %v, want %v", path, status, names, want)
		}
		if head.Get("X-Frame-Options") != "DENY" || !strings.Contains(head.Get("Content-Security-Policy"), "frame-ancestors 'none'") ||
			head.Get("Cache-Control") != "no-store" || head.Get("X-Content-Type-Options") != "nosniff" {
			t.Fatalf("%s: %v", path, head)
		}
		all := body + fmt.Sprint(head)
		for _, secret := range []string{"upstream-secret", pin, strings.TrimPrefix(pin, "sha256:"), "BEGIN ", f.srv.URL} {
			if strings.Contains(all, secret) {
				t.Fatalf("%s: the reply carries %q", path, secret)
			}
		}
		if status == 200 && body != "<html>grid</html>" {
			t.Fatalf("%s: the page was changed on the way: %q", path, body)
		}
	}
	f.answer(200, "application/x-msdownload", "MZ")
	if status, _, body := browse(t, host, adminAsk{path: "/"}); status != 502 || strings.Contains(body, "MZ") {
		t.Fatalf("a reply that is not a page or JSON: %d %q", status, body)
	}
}

func TestAdminErrorPagesNameNeitherTheServerAddressNorItsPort(t *testing.T) {
	absent := func(t *testing.T, f *adminFake, why, body string, head http.Header) {
		t.Helper()
		all := body + fmt.Sprint(head)
		for _, secret := range []string{f.srv.URL, strings.TrimPrefix(f.srv.URL, "https://"), f.srv.Listener.Addr().String(),
			"127.0.0.1:" + f.srv.URL[strings.LastIndex(f.srv.URL, ":")+1:], f.srv.URL[strings.LastIndex(f.srv.URL, ":")+1:]} {
			if strings.Contains(all, secret) {
				t.Fatalf("%s: the page carries %q: %q", why, secret, body)
			}
		}
	}
	f := newAdminFake(t)
	host, _ := adminUnder(t, f, pinOf(f.mine.Leaf))
	for _, c := range []struct {
		status int
		kind   string
		body   string
	}{{200, "application/x-msdownload", "MZ"}, {500, "text/plain", "boom"}, {404, "text/plain", "none"},
		{403, "application/json", `{"error":"admin_not_allowed"}`}, {403, "application/json", `{"error":"revoked"}`},
		{401, "application/json", `{"error":"unknown_client"}`}} {
		f.answer(c.status, c.kind, c.body)
		status, head, body := browse(t, host, adminAsk{path: "/"})
		if status < 400 {
			t.Fatalf("%d from the server was served as %d", c.status, status)
		}
		absent(t, f, fmt.Sprint("upstream ", c.status), body, head)
	}
	wrong, _ := adminUnder(t, f, pinOf(selfSigned(t).Leaf))
	status, head, body := browse(t, wrong, adminAsk{path: "/"})
	if status != 502 || !strings.Contains(body, errPin.Error()) {
		t.Fatalf("a wrong pin: %d %q", status, body)
	}
	absent(t, f, "a wrong pin", body, head)
	f.srv.Close()
	status, head, body = browse(t, host, adminAsk{path: "/"})
	if status != 502 {
		t.Fatalf("a server that is gone: %d %q", status, body)
	}
	absent(t, f, "a server that is gone", body, head)
}

func TestAdminAnswersARedirectFromTheServerWithAnErrorPageAndNoLocation(t *testing.T) {
	f := newAdminFake(t)
	host, _ := adminUnder(t, f, pinOf(f.mine.Leaf))
	for _, status := range []int{301, 302, 303, 307, 308} {
		for _, where := range []string{"", "https://elsewhere.example/x", "/admin/other"} {
			f.mu.Lock()
			f.where = where
			f.mu.Unlock()
			f.answer(status, "text/html; charset=utf-8", "<html>moved</html>")
			got, head, body := browse(t, host, adminAsk{path: "/"})
			if got != 502 || head.Get("Location") != "" || strings.Contains(body, "moved") || strings.Contains(body, "elsewhere") {
				t.Fatalf("%d with Location %q: %d %v %q", status, where, got, head, body)
			}
		}
	}
}

func TestAdminNamesTheFixWhenTheServerWillNotServeThisClient(t *testing.T) {
	f := newAdminFake(t)
	host, _ := adminUnder(t, f, pinOf(f.mine.Leaf))
	for said, want := range map[string]string{
		`{"error":"admin_not_allowed","fix":"<script>alert(1)</script>"}`: "mcm-engine clients admin laptop",
		`{"error":"revoked"}`:        "revoked",
		`{"error":"unknown_client"}`: "mcm-hook pair --replace",
	} {
		f.answer(403, "application/json", said)
		for _, path := range []string{"/", "/api/rules"} {
			status, head, body := browse(t, host, adminAsk{path: path})
			if status != 403 || !strings.Contains(body, want) || strings.Contains(body, "<script>") {
				t.Fatalf("%s after %s: %d %q", path, said, status, body)
			}
			if !strings.HasPrefix(head.Get("Content-Type"), "text/plain") {
				t.Fatalf("the refusal is %s", head.Get("Content-Type"))
			}
		}
	}
}

func TestAdminSendsNothingToAServerWithAnotherKey(t *testing.T) {
	f := newAdminFake(t)
	host, _ := adminUnder(t, f, pinOf(selfSigned(t).Leaf))
	status, _, body := browse(t, host, adminAsk{method: "POST", path: "/api/rules/7/metadata", body: `{"importance":2}`, head: goodWrite(host)})
	if status != 502 || !strings.Contains(body, errPin.Error()) || len(f.asked()) != 0 {
		t.Fatalf("%d %q, the server saw %q", status, body, f.asked())
	}
}

func TestAdminListensOnThisMachineOnlyAndRefusesAnyOtherAddress(t *testing.T) {
	scratchHome(t)
	for _, bind := range []string{"0.0.0.0", "::", "192.0.2.7", "localhost", "", "127.0.0.1:8090", "example.com"} {
		var out, errs bytes.Buffer
		code := adminTo(context.Background(), &out, &errs, []string{"--bind", bind})
		if code != 2 || !strings.Contains(errs.String(), "loopback") || out.Len() != 0 {
			t.Fatalf("--bind %q: %d %q", bind, code, errs.String())
		}
	}
	for _, args := range [][]string{{"--port", "x"}, {"--port", "70000"}, {"--port"}, {"--host", "0.0.0.0"}, {"0.0.0.0"}} {
		var out, errs bytes.Buffer
		if code := adminTo(context.Background(), &out, &errs, args); code != 2 || out.Len() != 0 {
			t.Fatalf("%v: %d %q", args, code, errs.String())
		}
	}
	for _, ip := range []string{"127.0.0.1", "127.0.0.2", "::1"} {
		if _, ok := loopbackIP(ip); !ok {
			t.Fatalf("%s is refused", ip)
		}
	}
}

func TestAdminNeedsAPairing(t *testing.T) {
	scratchHome(t)
	var out, errs bytes.Buffer
	if code := adminTo(context.Background(), &out, &errs, nil); code != 1 || !strings.Contains(errs.String(), "mcm-hook pair") || out.Len() != 0 {
		t.Fatalf("%d %q", code, errs.String())
	}
	t.Setenv("MCM_SERVER_URL", "http://127.0.0.1:9")
	errs.Reset()
	if code := adminTo(context.Background(), &out, &errs, nil); code != 1 || !strings.Contains(errs.String(), "paired") {
		t.Fatalf("an unpaired address was accepted: %d %q", code, errs.String())
	}
}

func TestAdminStopsWithItsCommandAndLeavesNothingListening(t *testing.T) {
	f := newAdminFake(t)
	host, stop := adminUnder(t, f, pinOf(f.mine.Leaf))
	if status, _, _ := browse(t, host, adminAsk{path: "/api/rules"}); status != 200 {
		t.Fatal(status)
	}
	idle, err := net.Dial("tcp", host)
	if err != nil {
		t.Fatal(err)
	}
	defer idle.Close()
	f.mu.Lock()
	f.hold = make(chan struct{})
	f.mu.Unlock()
	defer close(f.hold)
	slow := make(chan int, 1)
	go func() {
		conn, err := net.Dial("tcp", host)
		if err != nil {
			slow <- -1
			return
		}
		defer conn.Close()
		fmt.Fprintf(conn, "GET /api/rules HTTP/1.1\r\nHost: %s\r\n\r\n", host)
		resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
		if err != nil {
			slow <- 0
			return
		}
		slow <- resp.StatusCode
	}()
	for i := 0; len(f.asked()) < 2 && i < 200; i++ {
		time.Sleep(10 * time.Millisecond)
	}
	kept := adminStopWait
	adminStopWait = 300 * time.Millisecond
	defer func() { adminStopWait = kept }()
	began := time.Now()
	ended := make(chan error, 1)
	go func() { ended <- stop() }()
	select {
	case err := <-ended:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the forwarder was still running 5 s after its command was stopped, with a request in flight")
	}
	if took := time.Since(began); took > 3*time.Second {
		t.Fatalf("stopping took %s", took)
	}
	select {
	case <-slow:
	case <-time.After(5 * time.Second):
		t.Fatal("the request in flight was left open")
	}
	if conn, err := net.DialTimeout("tcp", host, time.Second); err == nil {
		conn.Close()
		t.Fatalf("%s still accepts a connection", host)
	}
}

// TestAdminRealServer runs the whole command against a real server, given by the Python suite (tests/test_admin_link_475.py).
func TestAdminRealServer(t *testing.T) {
	text := os.Getenv("ADMIN_SEAM_PAIRING")
	if text == "" {
		t.Skip("no server was given (ADMIN_SEAM_PAIRING)")
	}
	run := func(name string) {
		t.Helper()
		var argv []string
		if err := json.Unmarshal([]byte(os.Getenv(name)), &argv); err != nil || len(argv) == 0 {
			t.Fatalf("%s is not a command", name)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()
		cmd := exec.CommandContext(ctx, argv[0], argv[1:]...)
		cmd.WaitDelay = 10 * time.Second
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("%s: %v\n%s", name, err, out)
		}
	}
	scratchHome(t)
	if _, err := doPair(text, always()); err != nil {
		t.Fatal(err)
	}
	var out, errs bytes.Buffer
	if code := adminTo(context.Background(), &out, &errs, nil); code != 3 || !strings.Contains(errs.String(), "mcm-engine clients admin go-admin") || out.Len() != 0 {
		t.Fatalf("before the mark: %d %q %q", code, out.String(), errs.String())
	}
	run("ADMIN_SEAM_MARK")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	rd, wr := io.Pipe()
	done := make(chan int, 1)
	errs.Reset()
	go func() { done <- adminTo(ctx, wr, &errs, []string{"--port", "0"}) }()
	line, err := bufio.NewReader(rd).ReadString('\n')
	if err != nil || !strings.HasPrefix(line, "http://127.0.0.1:") {
		t.Fatalf("the address line: %q %v", line, err)
	}
	host := strings.TrimSuffix(strings.TrimPrefix(strings.TrimSpace(line), "http://"), "/")

	if status, _, body := browse(t, host, adminAsk{path: "/"}); status != 200 || !strings.Contains(strings.ToLower(body), "<html") {
		t.Fatalf("the page: %d", status)
	}
	if status, _, _ := browse(t, host, adminAsk{path: "/graph"}); status != 200 {
		t.Fatalf("the graph page: %d", status)
	}
	status, _, body := browse(t, host, adminAsk{path: "/api/rules"})
	var listed struct {
		Rules []struct {
			ID         int    `json:"id"`
			Title      string `json:"title"`
			Importance int    `json:"importance"`
		} `json:"rules"`
	}
	if status != 200 || json.Unmarshal([]byte(body), &listed) != nil || len(listed.Rules) != 1 || listed.Rules[0].Title != "numbat rule" {
		t.Fatalf("the rules: %d %q", status, body)
	}
	write := fmt.Sprintf("/api/rules/%d/metadata", listed.Rules[0].ID)
	hostile := map[string]string{"Origin": "https://elsewhere.example", "Content-Type": "text/plain"}
	if status, _, _ := browse(t, host, adminAsk{method: "POST", path: write, body: `{"importance":1}`, head: hostile}); status != 403 {
		t.Fatalf("a write from another site: %d", status)
	}
	if status, _, _ := browse(t, host, adminAsk{path: "/api/rules", host: "elsewhere.example:80"}); status != 403 {
		t.Fatalf("a read under another name: %d", status)
	}
	for _, path := range []string{"/mcp", "/api/v1/capabilities", "/api/rules/../../mcp"} {
		if status, _, _ := browse(t, host, adminAsk{path: path}); status != 404 {
			t.Fatalf("%s: %d", path, status)
		}
	}
	if status, _, body := browse(t, host, adminAsk{method: "POST", path: write, body: `{"importance":2}`, head: goodWrite(host)}); status != 200 {
		t.Fatalf("the page's own write: %d %q", status, body)
	}
	status, _, body = browse(t, host, adminAsk{path: "/api/rules"})
	if json.Unmarshal([]byte(body), &listed); status != 200 || listed.Rules[0].Importance != 2 {
		t.Fatalf("after the write: %d %q", status, body)
	}

	run("ADMIN_SEAM_UNMARK")
	if status, _, body := browse(t, host, adminAsk{path: "/api/rules"}); status != 403 || !strings.Contains(body, "mcm-engine clients admin go-admin") {
		t.Fatalf("after the mark was cleared: %d %q", status, body)
	}
	if status, _, _ := browse(t, host, adminAsk{method: "POST", path: write, body: `{"importance":0}`, head: goodWrite(host)}); status != 403 {
		t.Fatalf("a write after the mark was cleared: %d", status)
	}
	run("ADMIN_SEAM_MARK")
	if status, _, _ := browse(t, host, adminAsk{path: "/api/rules"}); status != 200 {
		t.Fatalf("after the mark was set again: %d", status)
	}
	run("ADMIN_SEAM_REVOKE")
	if status, _, body := browse(t, host, adminAsk{path: "/api/rules"}); status != 403 || !strings.Contains(body, "revoked") {
		t.Fatalf("after the client was revoked: %d %q", status, body)
	}

	cancel()
	select {
	case code := <-done:
		if code != 0 {
			t.Fatalf("stopped with %d: %s", code, errs.String())
		}
	case <-time.After(adminStopWait + 5*time.Second):
		t.Fatal("the command did not stop")
	}
	if conn, err := net.DialTimeout("tcp", host, time.Second); err == nil {
		conn.Close()
		t.Fatalf("%s still accepts a connection", host)
	}
	if strings.Contains(errs.String()+line, text) || strings.Contains(errs.String(), "BEGIN ") {
		t.Fatal("the command printed a secret")
	}
}
