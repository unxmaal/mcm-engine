package main

import (
	_ "embed"
	"os"
)

//go:embed switches.json
var embeddedSwitches []byte

// An unattended run reads what its schedule kept for a setting the environment leaves empty, and does not read
// a hidden setting at all.
var (
	settingKept   map[string]string
	settingHidden map[string]bool
)

// setting is MCM_<name>, or the plugin option of that name when MCM_<name> is not set at all.
func setting(name string) (string, bool) {
	if settingHidden[name] {
		return "", false
	}
	v, ok := os.LookupEnv("MCM_" + name)
	if !ok {
		v, ok = os.LookupEnv("CLAUDE_PLUGIN_OPTION_" + name)
	}
	if kept, has := settingKept[name]; has && v == "" {
		return kept, true
	}
	return v, ok
}

func settingValue(name string) string {
	v, _ := setting(name)
	return v
}

func debugSwitches([]byte) int {
	os.Stdout.Write(embeddedSwitches)
	return 0
}

// settingSources is each environment name that carries a value for the setting, with that value.
func settingSources(name string) [][2]string {
	var out [][2]string
	for _, full := range []string{"MCM_" + name, "CLAUDE_PLUGIN_OPTION_" + name} {
		if v, ok := os.LookupEnv(full); ok && v != "" {
			out = append(out, [2]string{full, v})
		}
	}
	return out
}
