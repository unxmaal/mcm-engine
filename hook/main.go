// mcm-hook is the mcm-engine client hook as one static binary (issue #294).
package main

import (
	"io"
	"os"
)

var commands = map[string]func([]byte) int{
	"hook":    runPreToolUse,
	"x-terms": debugTerms,
	"x-rank":  debugRank,
}

func main() {
	os.Exit(run(os.Args[1:]))
}

// run never reports a fault: a hook that cannot do its job allows the call and says nothing.
func run(args []string) (code int) {
	defer func() {
		if recover() != nil {
			code = 0
		}
	}()
	if len(args) == 0 {
		return 0
	}
	cmd, ok := commands[args[len(args)-1]]
	if !ok {
		return 0
	}
	raw, err := io.ReadAll(os.Stdin)
	if err != nil {
		return 0
	}
	return cmd(raw)
}
