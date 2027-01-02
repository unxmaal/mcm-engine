// mcm-hook is the mcm-engine client hook as one static binary (issue #294).
package main

import (
	"io"
	"os"
	"strings"
)

var commands = map[string]func([]byte) int{
	"hook":                  runPreToolUse,
	"session-start":         runSessionStart,
	"pre-compact":           runPreCompact,
	"session-end":           runSessionEnd,
	"user-prompt-submit":    runUserPromptSubmit,
	"post-tool-use-failure": runPostToolUseFailure,
	"picture":               runPicture,
	"prepare":               runPrepare,
	"stop":                  runStop,
	"subagent-start":        runSubagentStart,
	"subagent-stop":         runSubagentStop,
	"cognition-wake":        runCognitionWake,
	"version":               printVersion,
	"x-picture":             debugPicture,
	"x-kind":                debugKind,
	"x-prepare":             debugPrepare,
	"x-admit":               debugAdmit,
	"x-fixes":               debugFixes,
	"x-fit":                 debugFit,
	"x-terms":               debugTerms,
	"x-rank":                debugRank,
	"x-term":                debugTerm,
	"x-weight":              debugWeight,
	"x-switches":            debugSwitches,
	"x-judge":               debugJudge,
	"x-judge-table":         debugJudgeTable,
}

// preparedOnly are the commands the plain settings never wire; after the word "plugin" they run only in prepared mode.
var preparedOnly = map[string]bool{"prepare": true, "stop": true, "subagent-start": true, "subagent-stop": true, "cognition-wake": true}

var version = "dev"

func printVersion([]byte) int {
	os.Stdout.WriteString("mcm-hook " + version + "\n")
	return 0
}

func main() {
	os.Exit(run(os.Args[1:]))
}

// run never reports a fault from a hook event: a hook that cannot do its job allows the call and says nothing.
func run(args []string) (code int) {
	asked := false
	defer func() {
		if recover() != nil {
			code = 0
			if asked {
				code = 1
			}
		}
	}()
	if wantsHelp(args) {
		return printHelp()
	}
	if len(args) == 0 {
		return 0
	}
	for _, a := range args {
		if strings.HasPrefix(strings.TrimSpace(a), "mcm-pair-") {
			return runPair([]string{"a pairing string"})
		}
	}
	switch asked = true; args[0] {
	case "pair":
		return runPair(args[1:])
	case "status":
		return runStatus(args[1:])
	case "unpair":
		return runUnpair(args[1:])
	case "ruminate":
		return runRuminate(args[1:])
	case "admin":
		return runAdmin(args[1:])
	case "instructions":
		return runInstructions(args[1:])
	}
	asked = false
	for _, a := range args[:len(args)-1] {
		preparedArg = preparedArg || a == "prepared"
		noscanArg = noscanArg || a == "noscan"
		pluginMode = pluginMode || a == "plugin"
	}
	name := args[len(args)-1]
	if name == "mcp" {
		return runMCP()
	}
	if name == "version" {
		return printVersion(nil)
	}
	cmd, ok := commands[name]
	if !ok {
		return 0
	}
	if pluginMode && preparedOnly[name] && !prepared() {
		return 0
	}
	raw, err := io.ReadAll(os.Stdin)
	if err != nil {
		return 0
	}
	return cmd(raw)
}
