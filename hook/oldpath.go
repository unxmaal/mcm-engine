package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
)

// pairedOnlyDefault is whether plain HTTP to another machine is refused when MCM_PAIRED_ONLY is not set; it turns on in 6.0.0, with the server's.
const pairedOnlyDefault = false

const plainOffRelease = "6.0.0"

// pairedOnly reads MCM_PAIRED_ONLY; a value that is neither a yes nor a no refuses, since the user meant to set it.
func pairedOnly() bool {
	switch strings.ToLower(strings.TrimSpace(settingValue("PAIRED_ONLY"))) {
	case "":
		return pairedOnlyDefault
	case "0", "false", "off", "no":
		return false
	}
	return true
}

// beyondPlain says whether an address is plain HTTP to another machine, the path 6.0.0 turns off.
func beyondPlain(addr string) bool {
	u, err := url.Parse(strings.TrimSpace(addr))
	return err == nil && u.Scheme == "http" && u.Hostname() != "" && !onThisMachine(u.Hostname())
}

const commandForm = `{"mcpServers": {"mcm-engine": {"command": "mcm-hook", "args": ["mcp"]}}}`

const howToPair = "on the server run `mcm-engine pair --name NAME`, which prints one line; here run `mcm-hook pair` and paste it"

// clientStatus is what `mcm-hook status` knows; no member is a secret.
type clientStatus struct {
	Path       string    `json:"path"`
	Server     string    `json:"server"`
	Source     string    `json:"source"`
	KeyMatches *bool     `json:"server_key_matches,omitempty"`
	Accepted   bool      `json:"accepted"`
	Name       string    `json:"name,omitempty"`
	Problem    string    `json:"problem,omitempty"`
	Ignored    string    `json:"ignored,omitempty"`
	Leftover   string    `json:"old_address_still_set,omitempty"`
	PairedOnly bool      `json:"paired_only"`
	Default    bool      `json:"paired_only_default"`
	From       string    `json:"paired_only_from"`
	Next       string    `json:"next"`
	Ruminate   *rumState `json:"ruminate,omitempty"`
	Notice     string    `json:"notice,omitempty"`
	lines      []string
	code       int
}

func (s *clientStatus) say(line string) { s.lines = append(s.lines, line) }

// lookAround fills in what this machine would use and whether it works.
func lookAround(file string) clientStatus {
	s := clientStatus{Path: "none", PairedOnly: pairedOnly(), Default: pairedOnlyDefault, From: plainOffRelease, code: 1}
	cwd, _ := os.Getwd()
	old, _, oldSource := oldEndpoint(cwd)
	conf, err := serverSettings()
	if file != "" {
		if conf, err = readServerFile(file); err == nil && conf.Client == "" {
			err = fmt.Errorf("%s holds no pairing", file)
		}
	}
	if err != nil {
		if file == "" && errors.Is(err, errNoServer) && old != "" {
			s.Path, s.Server, s.Source = "old_address", shown(old), oldSource
			s.say("server: " + s.Server + " (the old address, from " + oldSource + ")")
			switch {
			case !beyondPlain(old):
				s.say("this client: not paired; it uses an address that is not plain HTTP to another machine, so " + plainOffRelease + " changes nothing for it")
				s.Next = "nothing has to change. To give this machine a key of its own and one request an event where it now makes four: " + howToPair + "."
			case s.PairedOnly:
				s.say("this client: not paired, and the old address is refused here (MCM_PAIRED_ONLY is on): the hook calls no server")
				s.Next = "pair this machine: " + howToPair + "."
			default:
				s.say("this client: not paired; it uses the old address, plain HTTP to another machine, where what is sent can be read on the way. It works in this release and is refused from " + plainOffRelease)
				s.Next = "pair this machine: " + howToPair + ". Then run `mcm-hook status` again."
			}
			return s
		}
		s.Problem = strings.TrimSuffix(err.Error(), ".")
		s.say("not set up: " + s.Problem + ". To pair this machine run `mcm-engine pair` on the server, then `mcm-hook pair` here.")
		s.Next = "pair this machine: " + howToPair + "."
		return s
	}
	s.Path, s.Server, s.Source, s.Name = "server_settings", shown(conf.URL), "settings", conf.Name
	if conf.Client != "" {
		s.Path, s.Source = "paired", "pairing"
	}
	s.say("server: " + s.Server)
	if note := ignoredNote(conf); note != "" {
		s.Ignored = note
		s.say("settings: " + note)
	}
	up, err := newUpstream(conf, pairTimeout)
	if err != nil {
		s.Problem = err.Error()
		s.say("settings: " + s.Problem)
		s.Next = "mend the setting named above, or pair this machine: " + howToPair + "."
		return s
	}
	defer up.client.CloseIdleConnections()
	ctx, cancel := context.WithTimeout(context.Background(), pairTimeout)
	defer cancel()
	status, _, raw, err := up.doMax(ctx, http.MethodGet, "/api/v1/capabilities", nil, listMax)
	if err != nil {
		s.Problem = withoutName(up.why(err))
		s.say("link: " + s.Problem)
		s.Next = "if the server is running and its key was not replaced, try again; else pair this machine again: " + howToPair + "."
		return s
	}
	if conf.Pin != "" {
		yes := true
		s.KeyMatches = &yes
		s.say("server key: matches the pin")
	}
	if status != http.StatusOK {
		s.Problem = withoutName(up.unexpected(status, raw))
		s.say("this client: " + s.Problem)
		s.Next = "pair this machine again: " + howToPair + " (`mcm-hook pair --replace` when the line is piped in)."
		return s
	}
	s.Accepted, s.code = true, 0
	if conf.Client == "" {
		s.say("this client: not paired; the server answers without a client key (" + up.how + ")")
		s.Next = "nothing has to change. To give this machine a key of its own: " + howToPair + "."
		return s
	}
	s.say(fmt.Sprintf("this client: paired as \"%s\" and accepted by the server", shown(conf.Name)))
	if old != "" && oldSource == ".mcp.json" {
		s.Leftover = oldSource
		s.say("old address: .mcp.json here still names " + shown(old) + "; the hook does not use it, but the agent does")
		s.Next = "take the entry with that url out of .mcp.json and put the command form in its place, so that the agent uses the pairing too: " + commandForm
		return s
	}
	s.Next = "nothing. This machine uses the paired link for the hook's calls, and for the agent's wherever its settings start `mcm-hook mcp`."
	return s
}

// statusTo says in plain words where the server is, which path this machine is on, whether it works, and the next step.
func statusTo(out io.Writer, args []string) int {
	asJSON := false
	var rest []string
	for _, a := range args {
		if a == "--json" {
			asJSON = true
		} else {
			rest = append(rest, a)
		}
	}
	file, _, ok := commandArgs(rest, false)
	if !ok {
		fmt.Fprintln(os.Stderr, "mcm-hook status: the arguments are --file PATH and --json.")
		return 2
	}
	s := lookAround(file)
	var scheduled []string
	s.Ruminate, scheduled = rumStateLines()
	s.lines = append(s.lines, scheduled...)
	cwd, _ := os.Getwd()
	if s.Notice = deniesRemovedNotice(cwd, !asJSON); s.Notice != "" {
		s.say(s.Notice)
	}
	if asJSON {
		raw, _ := json.MarshalIndent(s, "", "  ")
		fmt.Fprintln(out, string(raw))
		return s.code
	}
	for _, line := range s.lines {
		fmt.Fprintln(out, line)
	}
	fmt.Fprintln(out, "Next step: "+s.Next)
	return s.code
}
