package main

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

// testdata/shlex.json is Python's own answer for each input (null where it raises).
func TestShlexMatchesPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/shlex.json")
	if err != nil {
		t.Fatal(err)
	}
	var vectors []struct {
		In    string    `json:"in"`
		Punct *[]string `json:"punct"`
		Comm  *[]string `json:"comm"`
	}
	if err := json.Unmarshal(raw, &vectors); err != nil {
		t.Fatal(err)
	}
	if len(vectors) < 80 {
		t.Fatalf("only %d vectors", len(vectors))
	}
	check := func(name, in string, want *[]string, got []string, err error) {
		if want == nil {
			if err == nil {
				t.Errorf("%s(%q) = %q, Python raises", name, in, got)
			}
			return
		}
		if err != nil {
			t.Errorf("%s(%q) failed, Python gives %q", name, in, *want)
			return
		}
		if len(got) == 0 && len(*want) == 0 {
			return
		}
		if !reflect.DeepEqual(got, *want) {
			t.Errorf("%s(%q) = %q, Python gives %q", name, in, got, *want)
		}
	}
	for _, v := range vectors {
		got, err := shlexSplit(v.In, ";&|()", false)
		check("punct", v.In, v.Punct, got, err)
		got, err = shlexSplit(v.In, "", true)
		check("comments", v.In, v.Comm, got, err)
	}
}
