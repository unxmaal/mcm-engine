package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"mime"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// adminPrefix is the one part of the server the forwarder can ask for.
const adminPrefix = "/admin"

// adminMark is the header a write must carry; a page on another site cannot add it without the server's leave, which is never given.
const adminMark = "X-Mcm-Admin"

const (
	adminBodyMax   = 64 << 10
	adminReplyMax  = 64 << 20
	adminTimeout   = 60 * time.Second
	adminNotMarked = "admin_not_allowed"
)

// adminStopWait is how long a request in flight is given once the command is told to stop.
var adminStopWait = 5 * time.Second

var adminPages = map[string]string{"/": "/", "/index.html": "/", "/graph": "/graph", "/graph.html": "/graph"}
var adminReads = map[string]bool{"/api/rules": true, "/api/graph": true}
var adminWrite = regexp.MustCompile(`^/api/rules/[0-9]{1,18}/metadata$`)
var adminTypes = map[string]bool{"text/html": true, "application/json": true}

// adminProxy answers a browser on this machine with the server's admin pages, asked for over the paired link.
type adminProxy struct {
	up      *upstream
	name    string
	hosts   map[string]bool
	origins map[string]bool
}

func loopbackIP(text string) (net.IP, bool) {
	ip := net.ParseIP(text)
	return ip, ip != nil && ip.IsLoopback()
}

func newAdminProxy(up *upstream, name string, bind net.IP, port int) *adminProxy {
	p := &adminProxy{up: up, name: name, hosts: map[string]bool{}, origins: map[string]bool{}}
	names := []string{net.JoinHostPort(bind.String(), strconv.Itoa(port))}
	if bind.Equal(net.IPv4(127, 0, 0, 1)) || bind.Equal(net.IPv6loopback) {
		names = append(names, net.JoinHostPort("localhost", strconv.Itoa(port)))
	}
	for _, n := range names {
		p.hosts[n], p.origins["http://"+n] = true, true
	}
	return p
}

func (p *adminProxy) refuse(w http.ResponseWriter, status int, text string) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.WriteHeader(status)
	io.WriteString(w, "mcm-hook admin: "+text+"\n")
}

// allowed is the upstream path for a request, or the status and reason it is refused with. Nothing is sent before it passes.
func (p *adminProxy) allowed(r *http.Request) (string, int, string) {
	if !p.hosts[r.Host] {
		return "", http.StatusForbidden, "this is not the address the forwarder opened"
	}
	origin, site, path := r.Header.Get("Origin"), r.Header.Get("Sec-Fetch-Site"), r.URL.Path
	if origin != "" && !p.origins[origin] {
		return "", http.StatusForbidden, "a request from another site is not forwarded"
	}
	if r.URL.RawPath != "" || r.URL.Opaque != "" || r.URL.Host != "" {
		return "", http.StatusNotFound, "only the admin pages are forwarded"
	}
	switch {
	case adminPages[path] != "":
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			return "", http.StatusMethodNotAllowed, "a page is read with GET"
		}
		if r.URL.RawQuery != "" {
			return "", http.StatusNotFound, "a page takes no query"
		}
		return adminPrefix + adminPages[path], 0, ""
	case adminReads[path]:
		if r.Method != http.MethodGet {
			return "", http.StatusMethodNotAllowed, "this is read with GET"
		}
		if site != "" && site != "same-origin" && site != "none" {
			return "", http.StatusForbidden, "a request from another site is not forwarded"
		}
		if r.URL.RawQuery != "" {
			return adminPrefix + path + "?" + r.URL.RawQuery, 0, ""
		}
		return adminPrefix + path, 0, ""
	case adminWrite.MatchString(path):
		if r.Method != http.MethodPost {
			return "", http.StatusMethodNotAllowed, "a change is made with POST"
		}
		kind, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
		if origin == "" || (site != "" && site != "same-origin") || r.Header.Get(adminMark) != "1" || err != nil || kind != "application/json" || r.URL.RawQuery != "" {
			return "", http.StatusForbidden, "a change is forwarded only from the admin page itself"
		}
		return adminPrefix + path, 0, ""
	}
	return "", http.StatusNotFound, "only the admin pages are forwarded"
}

func (p *adminProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	h := w.Header()
	h.Set("Cache-Control", "no-store")
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("X-Frame-Options", "DENY")
	h.Set("Content-Security-Policy", "frame-ancestors 'none'")
	h.Set("Cross-Origin-Resource-Policy", "same-origin")
	h.Set("Referrer-Policy", "no-referrer")
	path, status, why := p.allowed(r)
	if status != 0 {
		p.refuse(w, status, why)
		return
	}
	var body io.Reader
	if r.Method == http.MethodPost {
		raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, adminBodyMax))
		if err != nil {
			p.refuse(w, http.StatusRequestEntityTooLarge, fmt.Sprintf("a change is at most %d bytes", adminBodyMax))
			return
		}
		body = strings.NewReader(string(raw))
	}
	ctx, cancel := context.WithTimeout(r.Context(), adminTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, r.Method, p.up.base+path, body)
	if err != nil {
		p.refuse(w, http.StatusBadGateway, "the request could not be made")
		return
	}
	req.Header.Set("User-Agent", "mcm-hook/"+version)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set(adminMark, "1")
	}
	resp, err := p.up.client.Do(req)
	if err != nil {
		p.refuse(w, http.StatusBadGateway, p.unnamed(p.up.why(err)))
		return
	}
	defer resp.Body.Close()
	kind, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	if resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusUnauthorized || resp.StatusCode/100 == 3 || !adminTypes[kind] {
		p.refuse(w, p.turned(resp.StatusCode), p.said(resp))
		return
	}
	page, err := io.ReadAll(io.LimitReader(resp.Body, adminReplyMax+1))
	if err != nil || len(page) > adminReplyMax {
		p.refuse(w, http.StatusBadGateway, "the server's reply could not be read whole")
		return
	}
	h.Set("Content-Type", kind+"; charset=utf-8")
	h.Set("Content-Length", strconv.Itoa(len(page)))
	w.WriteHeader(resp.StatusCode)
	if r.Method != http.MethodHead {
		w.Write(page)
	}
}

func (p *adminProxy) turned(status int) int {
	if status == http.StatusForbidden || status == http.StatusUnauthorized {
		return http.StatusForbidden
	}
	return http.StatusBadGateway
}

// said is why the server would not serve this client, in words written here: nothing of the server's reply is repeated.
func (p *adminProxy) said(resp *http.Response) string {
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
	text := string(raw)
	switch {
	case resp.StatusCode == http.StatusForbidden && strings.Contains(text, `"`+adminNotMarked+`"`):
		return fmt.Sprintf("the server does not show the admin pages to this client. On the server run `mcm-engine clients admin %s`, then load this page again", p.name)
	case resp.StatusCode == http.StatusForbidden && strings.Contains(text, `"revoked"`):
		return "this client was revoked on the server. Pair again: `mcm-hook pair --replace`"
	case resp.StatusCode == http.StatusForbidden || resp.StatusCode == http.StatusUnauthorized:
		return "the server does not know this client. Pair again: `mcm-hook pair --replace`"
	}
	return fmt.Sprintf("the server answered %d with something that is not an admin page; it may be older than this client", resp.StatusCode)
}

// unnamed is a message with the server's address, host and port taken out: a page says "the server" and nothing more.
func (p *adminProxy) unnamed(text string) string {
	text = withoutName(text)
	text = strings.ReplaceAll(text, "the server at "+p.up.base, "the server")
	text = strings.ReplaceAll(text, "at "+p.up.base, "")
	text = strings.ReplaceAll(text, p.up.base, "the server")
	if u, err := url.Parse(p.up.base); err == nil && u.Host != "" {
		text = strings.ReplaceAll(text, u.Host, "the server")
		if port := u.Port(); port != "" {
			text = strings.ReplaceAll(text, ":"+port, "")
		}
	}
	return text
}

// serveAdmin answers on ln until ctx ends, then stops within adminStopWait and leaves nothing listening.
func serveAdmin(ctx context.Context, ln net.Listener, p *adminProxy) error {
	srv := &http.Server{Handler: p, ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 30 * time.Second,
		WriteTimeout: adminTimeout + 10*time.Second, IdleTimeout: 60 * time.Second, MaxHeaderBytes: 64 << 10}
	done := make(chan error, 1)
	go func() { done <- srv.Serve(ln) }()
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
	}
	stop, cancel := context.WithTimeout(context.Background(), adminStopWait)
	defer cancel()
	if srv.Shutdown(stop) != nil {
		srv.Close()
	}
	<-done
	return nil
}

func runAdmin(args []string) int {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	return adminTo(ctx, os.Stdout, os.Stderr, args)
}

func adminTo(ctx context.Context, out, errs io.Writer, args []string) int {
	say := func(code int, text string) int {
		fmt.Fprintln(errs, "mcm-hook admin: "+text)
		return code
	}
	bind, port := "127.0.0.1", 0
	for i := 0; i < len(args); i++ {
		switch {
		case args[i] == "--port" && i+1 < len(args):
			n, err := strconv.Atoi(args[i+1])
			if err != nil || n < 0 || n > 65535 {
				return say(2, "--port takes a number from 0 to 65535; 0 lets the system choose")
			}
			port, i = n, i+1
		case args[i] == "--bind" && i+1 < len(args):
			bind, i = args[i+1], i+1
		default:
			return say(2, "the arguments are --port N and --bind ADDRESS (an address of this machine only, 127.0.0.1 unless given).")
		}
	}
	ip, ok := loopbackIP(bind)
	if !ok {
		return say(2, fmt.Sprintf("%q is not an address of this machine alone. The forwarder listens on loopback only (127.0.0.1 or ::1): "+
			"anything that can reach it can change the server's rules as this client.", bind))
	}
	conf, err := serverSettings()
	if err != nil && !errors.Is(err, errNoServer) {
		return say(1, withoutName(err.Error()))
	}
	if conf.Client == "" {
		return say(1, "the admin pages are served to a paired client only, and this machine is not paired: "+howToPair)
	}
	up, err := newUpstream(conf, adminTimeout)
	if err != nil {
		return say(1, withoutName(err.Error()))
	}
	defer up.client.CloseIdleConnections()
	ln, err := net.Listen("tcp", net.JoinHostPort(ip.String(), strconv.Itoa(port)))
	if err != nil {
		return say(1, fmt.Sprintf("cannot listen on %s: %s", net.JoinHostPort(ip.String(), strconv.Itoa(port)), err))
	}
	addr, ok := ln.Addr().(*net.TCPAddr)
	if !ok || !addr.IP.IsLoopback() {
		ln.Close()
		return say(1, "the listener is not on loopback, so it was closed")
	}
	p := newAdminProxy(up, conf.Name, addr.IP, addr.Port)
	if why := p.ready(ctx); why != "" {
		ln.Close()
		return say(3, why)
	}
	fmt.Fprintf(out, "http://%s/\n", net.JoinHostPort(addr.IP.String(), strconv.Itoa(addr.Port)))
	fmt.Fprintf(errs, "mcm-hook admin: the admin pages of %s, for this machine only, until this command is stopped (Ctrl-C).\n", up.base)
	if err := serveAdmin(ctx, ln, p); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return say(1, "the forwarder stopped: "+err.Error())
	}
	return 0
}

// ready asks the server for the admin page once, so a client it will not serve learns why before a browser does.
func (p *adminProxy) ready(ctx context.Context) string {
	ctx, cancel := context.WithTimeout(ctx, pairTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, p.up.base+adminPrefix+"/", nil)
	if err != nil {
		return "the request could not be made"
	}
	req.Header.Set("User-Agent", "mcm-hook/"+version)
	resp, err := p.up.client.Do(req)
	if err != nil {
		return p.unnamed(p.up.why(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusOK {
		io.Copy(io.Discard, io.LimitReader(resp.Body, adminReplyMax))
		return ""
	}
	return p.said(resp)
}
