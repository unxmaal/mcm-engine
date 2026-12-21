package main

import (
	_ "embed"
	"os"
)

//go:embed switches.json
var embeddedSwitches []byte

// setting is MCM_<name>, or the plugin option of that name when MCM_<name> is not set at all.
func setting(name string) (string, bool) {
	if v, ok := os.LookupEnv("MCM_" + name); ok {
		return v, true
	}
	return os.LookupEnv("CLAUDE_PLUGIN_OPTION_" + name)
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
