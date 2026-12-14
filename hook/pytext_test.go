package main

import (
	"reflect"
	"testing"
)

func TestPySplitLines(t *testing.T) {
	cases := map[string][]string{
		"":            nil,
		"a":           {"a"},
		"a\n":         {"a"},
		"a\n\nb":      {"a", "", "b"},
		"a\r\nb\rc":   {"a", "b", "c"},
		"a b\vc":      {"a", "b", "c"},
		"\n":          {""},
		"x\x0cy\x1cz": {"x", "y", "z"},
		"é\nü":        {"é", "ü"},
	}
	for in, want := range cases {
		if got := pySplitLines(in); !reflect.DeepEqual(got, want) {
			t.Errorf("pySplitLines(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestPySuffixAndStem(t *testing.T) {
	cases := []struct{ in, suffix, stem string }{
		{"a.py", ".py", "a"}, {"/x/y/a.tar.gz", ".gz", "a.tar"}, {".bashrc", "", ".bashrc"},
		{"noext", "", "noext"}, {"dir.d/file", "", "file"}, {"UP.PY", ".PY", "UP"}, {"", "", ""},
		{"a.", "", "a."}, {"x/a.py/", ".py", "a"}, {"x/./a.py/.", ".py", "a"}, {"..", "", ".."}, {"/", "", ""}, {"a..b", ".b", "a."},
	}
	for _, c := range cases {
		if got := pySuffix(c.in); got != c.suffix {
			t.Errorf("pySuffix(%q) = %q, want %q", c.in, got, c.suffix)
		}
		if got := pyStem(c.in); got != c.stem {
			t.Errorf("pyStem(%q) = %q, want %q", c.in, got, c.stem)
		}
	}
}

func TestMcpSuffix(t *testing.T) {
	cases := []struct {
		in, want string
		ok       bool
	}{
		{"mcp__mcm-engine__search", "search", true}, {"mcp__a__b__c", "b__c", true},
		{"mcp____x", "", false}, {"mcp__a__", "", false}, {"mcp__a", "", false},
		{"search", "", false}, {"mcp___a__b", "b", true},
	}
	for _, c := range cases {
		got, ok := mcpSuffix(c.in)
		if got != c.want || ok != c.ok {
			t.Errorf("mcpSuffix(%q) = %q, %v; want %q, %v", c.in, got, ok, c.want, c.ok)
		}
	}
}

func TestComplianceTool(t *testing.T) {
	yes := []string{"mcp__mcm-engine__search", "mcm-engine_search", "search", "mcp__x__read_rule", "kb_session_start"}
	no := []string{"mcp__mcm-engine__add_rule", "research", "Grep", "mcp__x__searching", ""}
	for _, n := range yes {
		if !isComplianceTool(n) {
			t.Errorf("%q should reset", n)
		}
	}
	for _, n := range no {
		if isComplianceTool(n) {
			t.Errorf("%q should not reset", n)
		}
	}
}

func TestEpochHasNoExponent(t *testing.T) {
	raw, _ := epoch(1797284042.082582).MarshalJSON()
	if string(raw) != "1797284042.082582" {
		t.Errorf("got %s", raw)
	}
}
