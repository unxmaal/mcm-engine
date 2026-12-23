package main

import "testing"

const (
	gh  = "fixture-gh-merge"
	add = "git-add-all"
)

// The command word of a segment is found behind shell keywords and a program's global flags (#501).
var commandWordCases = []struct{ name, cmd, want string }{
	{"for loop body", "for n in 4 5; do gh pr merge $n; done", gh},
	{"for loop body on one line each", "for n in 4 5\ndo\n  gh pr merge $n\ndone", gh},
	{"brace group", "{ gh pr merge 5; }", gh},
	{"brace group after a word", "echo go && { gh pr merge 5; }", gh},
	{"function body", "f() { gh pr merge 5; }; f", gh},
	{"then branch", "if true; then gh pr merge 5; fi", gh},
	{"else branch", "if false; then echo no; else gh pr merge 5; fi", gh},
	{"elif branch", "if false; then echo a; elif true; then gh pr merge 5; fi", gh},
	{"elif condition", "if false; then echo a; elif gh pr merge 5; then echo b; fi", gh},
	{"until condition", "until git add -A; do sleep 1; done", add},
	{"while body", "while true; do gh pr merge 5; done", gh},
	{"until body", "until false; do git add -A; done", add},
	{"while condition", "while gh pr merge 5; do sleep 1; done", gh},
	{"if condition", "if git add -A; then echo ok; fi", add},
	{"subshell", "( gh pr merge 5 )", gh},
	{"subshell without spaces", "(gh pr merge 5)", gh},
	{"bang", "! gh pr merge 5", gh},
	{"time", "time gh pr merge 5", gh},
	{"keyword then a wrapper", "for n in 1; do sudo -u root gh pr merge $n; done", gh},
	{"keyword then env assignment", "if true; then GH_TOKEN=x gh pr merge 5; fi", gh},
	{"nested keywords", "for n in 1; do if true; then { gh pr merge $n; }; fi; done", gh},
	{"bang in a brace group", "{ ! gh pr merge 5; }", gh},
	{"gh repo flag", "gh -R o/r pr merge 5", gh},
	{"gh long repo flag", "gh --repo o/r pr merge 5", gh},
	{"gh repo flag in a loop", "for n in 4 5; do gh -R o/r pr merge $n; done", gh},
	{"gh flags with values and without", "gh --repo=o/r --hostname h.example -R o/r pr merge 5", gh},
	{"git dir flag", "git -C dir add -A", add},
	{"git config flag", "git -c k=v add -A", add},
	{"git both flags in a loop", "for d in a b; do git -C $d -c k=v add -A; done", add},

	{"do as an argument", "echo do gh pr merge 5", ""},
	{"then as an argument", "echo then git add -A", ""},
	{"brace as an argument", "echo { gh pr merge 5 }", ""},
	{"keywords inside quotes", `echo "x; do gh pr merge 5; done"`, ""},
	{"then inside a commit message", `git commit -m "then git add -A"`, ""},
	{"do inside single quotes", "echo 'for n in 1; do git add -A; done'", ""},
	{"git add of a file named do", "git add do then", ""},
	{"gh pr view of a branch named then", "gh pr view then", ""},
	{"for list holding the words", "for x in git add -A; do echo $x; done", ""},
	{"loop of harmless commands", "for n in 4 5; do echo $n; done", ""},
	{"gh other subcommand with a repo flag", "gh -R o/r pr view 5", ""},
	{"gh merge armed", "for n in 4 5; do gh -R o/r pr merge $n --auto --squash; done", ""},
	{"git add of named files in a loop", "for f in a b; do git -C x add $f; done", ""},
	{"git commit mentioning add", "git -C dir commit -m 'git add -A'", ""},
	{"echo of a brace group", `echo "{ gh pr merge 5; }"`, ""},
}

func TestTheCommandWordIsFoundBehindShellKeywordsAndGlobalFlags(t *testing.T) {
	table := loadRules(embeddedRules)
	for _, c := range commandWordCases {
		if got := deniedBy(table, c.cmd, denyContext{}); got != c.want {
			t.Errorf("%s: %q denied by %q, want %q", c.name, c.cmd, got, c.want)
		}
	}
}
