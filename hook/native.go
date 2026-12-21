package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"sync"
)

// nativeURL stands where an MCP address would: the event's calls go to the server's API over the one upstream.
const nativeURL = "mcm-native:"

var native struct {
	mu   sync.Mutex
	made bool
	up   *upstream
	err  error
	said bool
}

// serverNamed says whether this machine has server settings: MCM_SERVER_URL or MCM_SERVER_PIN, or a settings file that exists.
func serverNamed() bool {
	if strings.TrimSpace(settingValue("SERVER_URL")) != "" || strings.TrimSpace(settingValue("SERVER_PIN")) != "" {
		return true
	}
	path, _, err := serverFile()
	if err != nil {
		return false
	}
	_, err = os.Stat(path)
	return err == nil
}

func forgetNative() {
	native.mu.Lock()
	defer native.mu.Unlock()
	if native.up != nil {
		native.up.client.CloseIdleConnections()
	}
	native.made, native.up, native.err, native.said = false, nil, nil, false
}

func nativeUpstream() (*upstream, error) {
	native.mu.Lock()
	defer native.mu.Unlock()
	if !native.made {
		native.made = true
		conf, err := serverSettings()
		if err == nil {
			native.up, err = newUpstream(conf, defaultTimeout)
		}
		native.err = err
	}
	return native.up, native.err
}

// nativeSay tells the user once, on stderr, why the server would not serve this machine; a hook's stdout stays its own.
func nativeSay(text string) {
	native.mu.Lock()
	defer native.mu.Unlock()
	if !native.said {
		native.said = true
		fmt.Fprintln(os.Stderr, text)
	}
}

// nativeResults is callResults over the API: one request a call, results in the shape an MCP tools/call gives.
func nativeResults(ctx context.Context, calls []toolCall) ([]map[string]any, error) {
	up, err := nativeUpstream()
	if err != nil {
		nativeSay("mcm-hook: " + err.Error())
		return nil, errMCP
	}
	out := make([]map[string]any, len(calls))
	errs := make([]error, len(calls))
	var wg sync.WaitGroup
	for i := range calls {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			args := calls[i].args
			if args == nil {
				args = map[string]any{}
			}
			body, err := json.Marshal(args)
			if err != nil {
				errs[i] = errMCP
				return
			}
			res, fault, err := up.call(ctx, calls[i].name, body)
			switch fault {
			case noSuchTool:
				errs[i] = errNoTool
			case linkFailed:
				if !isTimeout(err) {
					nativeSay(res.Content[0].Text)
				}
				errs[i] = err
			default:
				out[i] = map[string]any{"content": []any{map[string]any{"type": "text", "text": res.Content[0].Text}}, "isError": res.IsError}
			}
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
