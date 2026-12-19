package main

import (
	"os"
	"testing"
)

func TestThePluginRunsPreparedUnlessSwitchedOff(t *testing.T) {
	wasPlugin, wasWord := pluginMode, preparedArg
	defer func() { pluginMode, preparedArg = wasPlugin, wasWord }()
	preparedArg = false
	os.Unsetenv("CLAUDE_PLUGIN_OPTION_PREPARED")
	check := func(plugin bool, set bool, value string, want bool) {
		t.Helper()
		pluginMode = plugin
		if set {
			t.Setenv("MCM_PREPARED", value)
		} else {
			os.Unsetenv("MCM_PREPARED")
		}
		if prepared() != want {
			t.Errorf("plugin %v, MCM_PREPARED set %v %q: prepared %v", plugin, set, value, !want)
		}
	}
	check(true, false, "", true)
	check(true, true, "", true)
	check(true, true, " ", true)
	check(true, true, "1", true)
	for _, off := range []string{"0", "off", "No", "false", "maybe"} {
		check(true, true, off, false)
	}
	check(false, false, "", false)
	check(false, true, "", false)
	check(false, true, "yes", true)
	check(false, true, "0", false)
	os.Unsetenv("MCM_PREPARED")
	pluginMode = true
	t.Setenv("CLAUDE_PLUGIN_OPTION_PREPARED", "0")
	if prepared() {
		t.Error("the plugin option 0 did not turn prepared mode off")
	}
	t.Setenv("CLAUDE_PLUGIN_OPTION_PREPARED", "")
	if !prepared() {
		t.Error("an empty plugin option turned prepared mode off")
	}
}

func TestTheStagesOnThePreparedSwitchAreOnByDefaultAndTheProducersAreNot(t *testing.T) {
	for _, s := range loadSwitchDoc(t).Stages {
		want := s.Switch != "COGNITION" && s.Switch != "FEEDBACK"
		if s.OnByDefault != want {
			t.Errorf("stage %s (%s): on by default %v", s.Stage, s.Switch, s.OnByDefault)
		}
	}
}
