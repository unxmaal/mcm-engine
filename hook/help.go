package main

import (
	"os"
	"sort"
	"strings"
)

const helpText = `mcm-hook is the mcm-engine client: a hook for coding agents, and the link to the server.

usage: mcm-hook COMMAND [ARGUMENTS]

  pair      pair this machine with a server; paste the line ` + "`mcm-engine pair`" + ` printed there
  status    where the server is, whether this machine is accepted, and the next step (--json)
  unpair    forget the pairing on this machine
  instructions  show the lines a project's CLAUDE.md or AGENTS.md needs, and offer to add them
  ruminate  link related entries in the store (run, report, schedule)
  admin     open the admin pages over the paired link
  mcp       serve the store to an agent as an MCP server on stdin and stdout
  version   print the version

` + "`mcm-hook COMMAND --help`" + ` names that command's arguments.

Events, run by the agent's settings with JSON on stdin:
`

// personHere: is a person typing, rather than a host sending an event.
var personHere = func() bool { return atTerminal(os.Stdin) }

func wantsHelp(args []string) bool {
	if len(args) == 0 {
		return personHere()
	}
	return args[0] == "--help" || args[0] == "-h" || args[0] == "help"
}

func printHelp() int {
	var events []string
	for name := range commands {
		if !strings.HasPrefix(name, "x-") && name != "version" {
			events = append(events, name)
		}
	}
	sort.Strings(events)
	os.Stdout.WriteString(helpText + "  " + strings.Join(events, "\n  ") + "\n")
	return 0
}
