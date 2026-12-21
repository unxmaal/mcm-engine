package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// MCP tool calls over streamable HTTP: the little of the protocol a tool call needs.

const (
	protocolVersion = "2025-03-26"
	mcpAccept       = "application/json, text/event-stream"
)

var errMCP = errors.New("mcp: no usable reply")

type toolCall struct {
	name string
	args map[string]any
}

type kv struct {
	key string
	val json.RawMessage
}

// orderedObject returns a JSON object's members in file order.
func orderedObject(raw []byte) ([]kv, bool) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	tok, err := dec.Token()
	if err != nil || tok != json.Delim('{') {
		return nil, false
	}
	var out []kv
	for dec.More() {
		k, err := dec.Token()
		if err != nil {
			return nil, false
		}
		key, _ := k.(string)
		var val json.RawMessage
		if dec.Decode(&val) != nil {
			return nil, false
		}
		out = append(out, kv{key, val})
	}
	return out, true
}

func member(obj []kv, key string) (json.RawMessage, bool) {
	var found json.RawMessage
	ok := false
	for _, m := range obj {
		if m.key == key {
			found, ok = m.val, true
		}
	}
	return found, ok
}

// mcpEndpoint is where an event's calls go: the server's API when a pairing or server settings exist, else
// MCM_MCP_URL, else the first http server in .mcp.json; MCM_MCP_TOKEN adds a bearer token when no auth header is set.
func mcpEndpoint(cwd string) (string, map[string]string) {
	if serverNamed() {
		return nativeURL, map[string]string{}
	}
	url, headers, _ := oldEndpoint(cwd)
	if url != "" && pairedOnly() && beyondPlain(url) {
		nativeSay("mcm-hook: " + shown(url) + " is plain HTTP to another machine, which is turned off (MCM_PAIRED_ONLY). Nothing was sent. Pair this machine: `mcm-engine pair` on the server, then `mcm-hook pair` here.")
		return "", map[string]string{}
	}
	return url, headers
}

// oldEndpoint is the MCP address an unpaired machine's events use, and where it was found: MCM_MCP_URL or .mcp.json.
func oldEndpoint(cwd string) (string, map[string]string, string) {
	envURL := pyStrip(settingValue("MCP_URL"))
	source := "MCM_MCP_URL"
	url := envURL
	headers := map[string]string{}
	seen := map[string]bool{}
files:
	for _, base := range []string{sessionDir(cwd), sessionHome(cwd)} {
		p := filepath.Join(base, ".mcp.json")
		if seen[p] {
			continue
		}
		seen[p] = true
		raw, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		if _, err := decodeJSON(raw); err != nil {
			continue
		}
		root, ok := orderedObject(raw)
		if !ok {
			continue
		}
		serversRaw, _ := member(root, "mcpServers")
		servers, ok := orderedObject(serversRaw)
		if !ok {
			continue
		}
		for _, s := range servers {
			v, err := decodeJSON(s.val)
			if err != nil {
				continue
			}
			entry, ok := v.(map[string]any)
			if !ok {
				continue
			}
			entryURL, _ := entry["url"].(string)
			if entryURL == "" {
				continue
			}
			if t, has := entry["type"]; has {
				if ts, _ := t.(string); ts != "http" {
					continue
				}
			}
			if envURL != "" && entryURL != envURL {
				continue
			}
			if url == "" {
				url, source = entryURL, ".mcp.json"
			}
			if _, isDict := entry["headers"].(map[string]any); isDict {
				hs, _ := orderedObject(s.val)
				hraw, _ := member(hs, "headers")
				pairs, _ := orderedObject(hraw)
				headers = map[string]string{}
				for _, h := range pairs {
					hv, _ := decodeJSON(h.val)
					headers[h.key] = pyStr(hv)
				}
			}
			break files
		}
	}
	if token := pyStrip(settingValue("MCP_TOKEN")); token != "" {
		hasAuth := false
		for k := range headers {
			if strings.EqualFold(k, "authorization") {
				hasAuth = true
			}
		}
		if !hasAuth {
			headers["Authorization"] = "Bearer " + token
		}
	}
	if url == "" {
		return "", map[string]string{}, ""
	}
	return url, headers, source
}

var httpClient = &http.Client{}

func idMatches(msg map[string]any, want *int) bool {
	id, has := msg["id"]
	if want == nil {
		return !has || id == nil
	}
	f, ok := asFloat(id)
	if _, isBool := id.(bool); isBool {
		return false
	}
	return ok && f == float64(*want)
}

// readMessage is the JSON-RPC message answering want, from a JSON or an SSE body.
func readMessage(resp *http.Response, want *int) (map[string]any, error) {
	if !strings.Contains(strings.ToLower(resp.Header.Get("Content-Type")), "text/event-stream") {
		raw, err := io.ReadAll(resp.Body)
		if err != nil {
			return nil, err
		}
		if pyStrip(string(raw)) == "" {
			return nil, nil
		}
		v, err := decodeJSON(raw)
		if err != nil {
			return nil, errMCP
		}
		msg, _ := v.(map[string]any)
		return msg, nil
	}
	var data []string
	rd := bufio.NewReader(resp.Body)
	for {
		line, err := rd.ReadString('\n')
		if line != "" {
			text := strings.TrimRight(strings.ToValidUTF8(line, "�"), "\r\n")
			switch {
			case strings.HasPrefix(text, "data:"):
				data = append(data, pyLstrip(text[5:]))
			case text == "" && len(data) > 0:
				v, perr := decodeJSON([]byte(strings.Join(data, "\n")))
				if perr != nil {
					return nil, errMCP
				}
				data = nil
				if msg, ok := v.(map[string]any); ok && idMatches(msg, want) {
					return msg, nil
				}
			}
		}
		if err == io.EOF {
			return nil, nil
		}
		if err != nil {
			return nil, err
		}
	}
}

func mcpPost(ctx context.Context, url string, headers map[string]string, payload map[string]any, want *int) (map[string]any, http.Header, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return nil, nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", mcpAccept)
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return nil, nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return nil, nil, errMCP
	}
	msg, err := readMessage(resp, want)
	return msg, resp.Header, err
}

func mcpResult(msg map[string]any) (map[string]any, error) {
	if msg == nil || truthy(msg["error"]) {
		if e := dict(msg["error"]); e != nil {
			text, _ := e["message"].(string)
			if code, _ := asInt(e["code"]); code == -32601 || strings.Contains(strings.ToLower(text), "unknown tool") {
				return nil, errNoTool
			}
		}
		return nil, errMCP
	}
	if !truthy(msg["result"]) {
		return map[string]any{}, nil
	}
	res, ok := msg["result"].(map[string]any)
	if !ok {
		return nil, errMCP
	}
	return res, nil
}

func mcpText(result map[string]any) (string, error) {
	if !truthy(result["content"]) {
		return "", nil
	}
	blocks, ok := result["content"].([]any)
	if !ok {
		return "", errMCP
	}
	var parts []string
	for _, b := range blocks {
		block, ok := b.(map[string]any)
		if !ok {
			continue
		}
		if t, _ := block["type"].(string); t != "text" {
			continue
		}
		text, has := block["text"]
		if !has {
			parts = append(parts, "")
			continue
		}
		s, ok := text.(string)
		if !ok {
			return "", errMCP
		}
		parts = append(parts, s)
	}
	return strings.Join(parts, "\n"), nil
}

// callTools runs the calls in one MCP session, concurrently, and returns each
// one's text in order. A zero timeout means no limit.
func callTools(url string, headers map[string]string, calls []toolCall, timeout time.Duration) ([]string, error) {
	results, err := callResults(url, headers, calls, timeout)
	if err != nil {
		return nil, err
	}
	out := make([]string, len(results))
	for i, r := range results {
		if out[i], err = mcpText(r); err != nil {
			return nil, err
		}
	}
	return out, nil
}

// callResults is callTools with each call's whole result.
func callResults(url string, headers map[string]string, calls []toolCall, timeout time.Duration) ([]map[string]any, error) {
	ctx := context.Background()
	if timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, timeout)
		defer cancel()
	}
	if url == nativeURL {
		return nativeResults(ctx, calls)
	}
	zero := 0
	init, respHeaders, err := mcpPost(ctx, url, headers, map[string]any{
		"jsonrpc": "2.0", "id": 0, "method": "initialize",
		"params": map[string]any{
			"protocolVersion": protocolVersion, "capabilities": map[string]any{},
			"clientInfo": map[string]any{"name": "mcm-engine-hook", "version": "1"},
		},
	}, &zero)
	if err != nil {
		return nil, err
	}
	res, err := mcpResult(init)
	if err != nil {
		return nil, err
	}
	version := protocolVersion
	if truthy(res["protocolVersion"]) {
		v, ok := res["protocolVersion"].(string)
		if !ok {
			return nil, errMCP
		}
		version = v
	}
	session := map[string]string{}
	for k, v := range headers {
		session[k] = v
	}
	session["MCP-Protocol-Version"] = version
	sid := respHeaders.Get("Mcp-Session-Id")
	if sid != "" {
		session["Mcp-Session-Id"] = sid
		defer mcpClose(url, session)
	}
	if _, _, err := mcpPost(ctx, url, session, map[string]any{
		"jsonrpc": "2.0", "method": "notifications/initialized"}, nil); err != nil {
		return nil, err
	}
	out := make([]map[string]any, len(calls))
	errs := make([]error, len(calls))
	var wg sync.WaitGroup
	for i := range calls {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			id := i + 1
			msg, _, err := mcpPost(ctx, url, session, map[string]any{
				"jsonrpc": "2.0", "id": id, "method": "tools/call",
				"params": map[string]any{"name": calls[i].name, "arguments": calls[i].args},
			}, &id)
			if err == nil {
				out[i], err = mcpResult(msg)
			}
			errs[i] = err
		}(i)
	}
	wg.Wait()
	for _, err := range errs {
		if err != nil {
			return nil, err
		}
	}
	return out, nil
}

func mcpClose(url string, headers map[string]string) {
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodDelete, url, nil)
	if err != nil {
		return
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	if resp, err := httpClient.Do(req); err == nil {
		resp.Body.Close()
	}
}

func isTimeout(err error) bool {
	if errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	var t interface{ Timeout() bool }
	return errors.As(err, &t) && t.Timeout()
}
