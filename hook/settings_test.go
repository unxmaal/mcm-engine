package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"
)

type switchDoc struct {
	Stages []struct {
		Stage       string `json:"stage"`
		Issue       int    `json:"issue"`
		Switch      string `json:"switch"`
		Values      string `json:"values"`
		Default     string `json:"default"`
		OnByDefault bool   `json:"on_by_default"`
		Acceptance  string `json:"acceptance"`
		Evidence    string `json:"evidence"`
		Note        string `json:"note"`
	} `json:"stages"`
	Options []struct {
		Name        string `json:"name"`
		Title       string `json:"title"`
		Description string `json:"description"`
		Sensitive   bool   `json:"sensitive"`
	} `json:"options"`
	Settings []string `json:"settings"`
}

func loadSwitchDoc(t *testing.T) switchDoc {
	t.Helper()
	var doc switchDoc
	if err := json.Unmarshal(embeddedSwitches, &doc); err != nil {
		t.Fatal(err)
	}
	return doc
}

// onBeforeAcceptance are the stages on by default without a met acceptance: each needs an off switch and a note.
var onBeforeAcceptance = map[string]string{
	"1":    "the count nag was retired in #295 and MCM_COUNT_NAG=1 brings it back",
	"6":    "stored hook rows can only add to the embedded table and MCM_KB_RULES=0 turns them off",
	"3":    "the lookup is off the blocking path and MCM_PREPARED=0 turns it off (#396)",
	"4":    "admission is bounded per call and per session and MCM_PREPARED=0 turns it off (#396)",
	"5":    "the fix ask skips planned reds, hand-overs come as one note, and MCM_PREPARED=0 turns it off (#396)",
	"work": "silent with no tracker, a bounded block once per session start, and MCM_WORK_STATE=0 turns it off (#292, 2026-12-19)",
}

func TestAPluginOptionIsReadOnlyWhenTheSettingIsUnset(t *testing.T) {
	os.Unsetenv("MCM_FEEDBACK")
	os.Unsetenv("CLAUDE_PLUGIN_OPTION_FEEDBACK")
	if v, ok := setting("FEEDBACK"); ok || v != "" {
		t.Fatalf("nothing set: %q %v", v, ok)
	}
	t.Setenv("CLAUDE_PLUGIN_OPTION_FEEDBACK", "live")
	if v, ok := setting("FEEDBACK"); !ok || v != "live" {
		t.Fatalf("option alone: %q %v", v, ok)
	}
	if feedbackMode() != "live" {
		t.Fatal("the option did not reach the switch")
	}
	t.Setenv("MCM_FEEDBACK", "shadow")
	if v, _ := setting("FEEDBACK"); v != "shadow" || feedbackMode() != "shadow" {
		t.Fatalf("the setting must win: %q", v)
	}
	t.Setenv("MCM_FEEDBACK", "")
	if v, ok := setting("FEEDBACK"); !ok || v != "" || feedbackMode() != "off" {
		t.Fatalf("a setting that is set and empty still wins: %q %v", v, ok)
	}
}

func TestEveryPluginOptionReachesItsReader(t *testing.T) {
	for _, name := range []string{"PREPARED", "COUNT_NAG", "KB_RULES", "COGNITION", "FEEDBACK", "WORK_STATE", "MCP_URL", "MCP_TOKEN"} {
		os.Unsetenv("MCM_" + name)
	}
	t.Setenv("CLAUDE_PLUGIN_OPTION_WORK_STATE", "1")
	t.Setenv("CLAUDE_PLUGIN_OPTION_PREPARED", "1")
	t.Setenv("CLAUDE_PLUGIN_OPTION_KB_RULES", "0")
	t.Setenv("CLAUDE_PLUGIN_OPTION_COGNITION", "live")
	t.Setenv("CLAUDE_PLUGIN_OPTION_MCP_URL", "http://127.0.0.1:9/mcp")
	t.Setenv("CLAUDE_PLUGIN_OPTION_MCP_TOKEN", "s3cret")
	preparedArg = false
	if !prepared() || kbRulesOn() || cognitionMode() != "live" || !workStateOn() {
		t.Fatalf("prepared %v kb rules %v cognition %s work state %v", prepared(), kbRulesOn(), cognitionMode(), workStateOn())
	}
	url, headers := mcpEndpoint(t.TempDir())
	if url != "http://127.0.0.1:9/mcp" || headers["Authorization"] != "Bearer s3cret" {
		t.Fatalf("endpoint %q %v", url, headers)
	}
}

func TestEverySettingTheCodeReadsIsListedAndReadThroughOneFunction(t *testing.T) {
	doc := loadSwitchDoc(t)
	listed := map[string]bool{}
	for _, s := range doc.Stages {
		listed[s.Switch] = true
	}
	for _, o := range doc.Options {
		listed[o.Name] = true
	}
	for _, s := range doc.Settings {
		if listed[s] {
			t.Errorf("%s is listed twice", s)
		}
		listed[s] = true
	}
	files, err := filepath.Glob("*.go")
	if err != nil || len(files) < 10 {
		t.Fatal(err, files)
	}
	call := regexp.MustCompile(`\bsetting(?:Value)?\("([A-Z0-9_]+)"\)`)
	direct := regexp.MustCompile(`(?:Getenv|LookupEnv)\("(?:MCM_|CLAUDE_PLUGIN_OPTION)|"CLAUDE_PLUGIN_OPTION_`)
	read := map[string]bool{}
	for _, f := range files {
		if strings.HasSuffix(f, "_test.go") {
			continue
		}
		raw, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		for _, m := range call.FindAllStringSubmatch(string(raw), -1) {
			read[m[1]] = true
		}
		if f != "settings.go" && direct.Match(raw) {
			t.Errorf("%s reads a setting without setting()", f)
		}
	}
	var missing, dead []string
	for name := range read {
		if !listed[name] {
			missing = append(missing, name)
		}
	}
	for name := range listed {
		if !read[name] {
			dead = append(dead, name)
		}
	}
	sort.Strings(missing)
	sort.Strings(dead)
	if len(missing) > 0 || len(dead) > 0 || len(read) < 15 {
		t.Fatalf("read but not listed %v; listed but not read %v; %d read", missing, dead, len(read))
	}
}

func TestTheOptionsAreTheStageSwitchesAndTheServer(t *testing.T) {
	doc := loadSwitchDoc(t)
	want := map[string]bool{"MCP_URL": true, "MCP_TOKEN": true}
	for _, s := range doc.Stages {
		want[s.Switch] = true
	}
	got := map[string]bool{}
	for _, o := range doc.Options {
		if got[o.Name] || !want[o.Name] {
			t.Errorf("option %s is repeated or is not a stage switch", o.Name)
		}
		got[o.Name] = true
		if o.Title == "" || o.Description == "" || strings.Contains(o.Description, "\n") {
			t.Errorf("option %s needs a title and a one-line description", o.Name)
		}
		if o.Sensitive != (o.Name == "MCP_TOKEN") {
			t.Errorf("option %s: only the token is sensitive", o.Name)
		}
	}
	if len(got) != len(want) {
		t.Fatalf("options %v, want %v", got, want)
	}
}

func TestAStageWhoseAcceptanceIsNotMetIsOffByDefault(t *testing.T) {
	doc := loadSwitchDoc(t)
	seen := map[string]bool{}
	for _, s := range doc.Stages {
		if seen[s.Stage] || s.Issue < 293 || (s.Issue > 303 && s.Issue != 356) || s.Switch == "" || s.Values == "" || s.Default == "" {
			t.Errorf("stage %q is repeated or incomplete", s.Stage)
		}
		seen[s.Stage] = true
		switch s.Acceptance {
		case "met", "not met", "not measured":
		default:
			t.Errorf("stage %s: acceptance %q", s.Stage, s.Acceptance)
		}
		if s.Evidence == "" || strings.Contains(s.Evidence, "\n") {
			t.Errorf("stage %s needs one line of evidence", s.Stage)
		}
		_, excused := onBeforeAcceptance[s.Stage]
		if excused != (s.OnByDefault && s.Acceptance != "met") {
			t.Errorf("stage %s: on by default %v with acceptance %q", s.Stage, s.OnByDefault, s.Acceptance)
		}
		if excused && s.Note == "" {
			t.Errorf("stage %s is on before its acceptance and says nothing about it", s.Stage)
		}
	}
	for _, stage := range []string{"1", "2", "3", "4", "5", "6", "7", "8", "9", "work"} {
		if !seen[stage] {
			t.Errorf("no row for stage %s", stage)
		}
	}
	bySwitch := map[string]bool{}
	for _, s := range doc.Stages {
		if s.OnByDefault {
			bySwitch[s.Switch] = true
		}
	}
	for _, s := range doc.Stages {
		if bySwitch[s.Switch] != s.OnByDefault {
			t.Errorf("stage %s shares %s with a stage that has another default", s.Stage, s.Switch)
		}
	}
}

func TestTheDefaultsInTheTableAreTheDefaultsInTheCode(t *testing.T) {
	for _, name := range []string{"PREPARED", "COUNT_NAG", "KB_RULES", "COGNITION", "FEEDBACK", "WORK_STATE"} {
		os.Unsetenv("MCM_" + name)
		os.Unsetenv("CLAUDE_PLUGIN_OPTION_" + name)
	}
	wasPlugin := pluginMode
	defer func() { pluginMode = wasPlugin }()
	preparedArg, pluginMode = false, true // the default is the plugin's wiring; install-hook writes the word instead
	on := map[string]bool{"PREPARED": prepared(), "COUNT_NAG": !countNagOn(), "KB_RULES": kbRulesOn(),
		"COGNITION": cognitionMode() == "live", "FEEDBACK": feedbackMode() != "off", "WORK_STATE": workStateOn()}
	for _, s := range loadSwitchDoc(t).Stages {
		got, known := on[s.Switch]
		if !known || got != s.OnByDefault {
			t.Errorf("stage %s (%s): the table says on by default %v, the code says %v", s.Stage, s.Switch, s.OnByDefault, got)
		}
	}
}
