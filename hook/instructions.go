package main

import (
	"bufio"
	"bytes"
	_ "embed"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
)

// The lines a project's instruction file needs for its agents to act on the hook (#523). The README shows the same text.
//
//go:embed instructions.md
var instructionsText string

const (
	instrStart = "<!-- mcm-engine:start -->"
	instrEnd   = "<!-- mcm-engine:end -->"
	instrHint  = "In a project, `mcm-hook instructions` shows the lines that tell its agents to use the knowledge base, and offers to add them."
)

var errMarkers = errors.New("its mcm-engine marker lines are broken or doubled, so nothing was changed; fix or delete them by hand")

func instrBlockText() string { return strings.ReplaceAll(instructionsText, "\r\n", "\n") }

func instrBlock(eol string) []byte {
	return []byte(strings.ReplaceAll(instrStart+"\n"+instrBlockText()+instrEnd+"\n", "\n", eol))
}

// findBlock is where the block lies, its line ends included; from is -1 when there is none.
func findBlock(raw []byte) (from, to int, err error) {
	from, to = -1, -1
	for at := 0; at < len(raw); {
		end := len(raw)
		if n := bytes.IndexByte(raw[at:], '\n'); n >= 0 {
			end = at + n + 1
		}
		switch strings.TrimSpace(string(raw[at:end])) {
		case instrStart:
			if from >= 0 {
				return -1, -1, errMarkers
			}
			from = at
		case instrEnd:
			if from < 0 || to >= 0 {
				return -1, -1, errMarkers
			}
			to = end
		}
		at = end
	}
	if (from < 0) != (to < 0) {
		return -1, -1, errMarkers
	}
	return from, to, nil
}

func splice(raw []byte, from, to int, mid []byte) []byte {
	return append(append(append([]byte{}, raw[:from]...), mid...), raw[to:]...)
}

func eolOf(raw []byte) string {
	if bytes.Contains(raw, []byte("\r\n")) {
		return "\r\n"
	}
	return "\n"
}

func withBlock(raw []byte) ([]byte, error) {
	from, to, err := findBlock(raw)
	if err != nil {
		return nil, err
	}
	eol := eolOf(raw)
	block := instrBlock(eol)
	if from >= 0 {
		if !bytes.HasSuffix(raw[:to], []byte("\n")) {
			block = bytes.TrimSuffix(block, []byte(eol))
		}
		return splice(raw, from, to, block), nil
	}
	if len(raw) == 0 {
		return block, nil
	}
	gap := eol
	if !bytes.HasSuffix(raw, []byte("\n")) {
		gap += eol
	}
	return splice(raw, len(raw), len(raw), append([]byte(gap), block...)), nil
}

// withoutBlock also takes the one blank line withBlock put before the block.
func withoutBlock(raw []byte) ([]byte, error) {
	from, to, err := findBlock(raw)
	if err != nil || from < 0 {
		return raw, err
	}
	if eol := eolOf(raw); bytes.HasSuffix(raw[:from], []byte(eol+eol)) {
		from -= len(eol)
	}
	return splice(raw, from, to, nil), nil
}

func instrTarget(dir, file string) string {
	if file != "" {
		if filepath.IsAbs(file) {
			return file
		}
		return filepath.Join(dir, file)
	}
	for _, name := range []string{"CLAUDE.md", "AGENTS.md"} {
		if _, err := os.Stat(filepath.Join(dir, name)); err == nil {
			return filepath.Join(dir, name)
		}
	}
	return filepath.Join(dir, "CLAUDE.md")
}

// readOrNone is the file's bytes, or nil when it does not exist.
func readOrNone(path string) ([]byte, error) {
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	return raw, err
}

// replaceFile writes through a link, keeps the mode, and changes nothing if the file is no longer what was read.
func replaceFile(path string, was, now []byte) error {
	if real, err := filepath.EvalSymlinks(path); err == nil {
		path = real
	} else if _, lerr := os.Lstat(path); lerr == nil {
		return errors.New("it is a link to nothing, so it was left as it is")
	}
	mode := os.FileMode(0o644)
	if info, err := os.Stat(path); err == nil {
		mode = info.Mode().Perm()
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), ".mcm-hook-*.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, err = tmp.Write(now)
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Chmod(tmp.Name(), mode)
	}
	if err != nil {
		return err
	}
	if again, err := readOrNone(path); err != nil || !bytes.Equal(again, was) {
		return errors.New("it changed while this ran, so it was left as it is; run the command again")
	}
	if len(now) == 0 {
		return os.Remove(path)
	}
	return os.Rename(tmp.Name(), path)
}

func instrArgs(args []string) (file string, write, remove, ok bool) {
	for i := 0; i < len(args); i++ {
		switch {
		case args[i] == "--write":
			write = true
		case args[i] == "--remove":
			remove = true
		case args[i] == "--file" && i+1 < len(args) && args[i+1] != "":
			i++
			file = args[i]
		default:
			return "", false, false, false
		}
	}
	return file, write, remove, !(write && remove)
}

func runInstructions(args []string) int {
	dir, err := os.Getwd()
	if err != nil {
		fmt.Fprintln(os.Stderr, "mcm-hook instructions: the current folder cannot be read.")
		return 1
	}
	return instructTo(os.Stdin, os.Stdout, os.Stderr, dir, atTerminal(os.Stdin), args)
}

func instructTo(in io.Reader, out, errOut io.Writer, dir string, person bool, args []string) int {
	file, write, remove, ok := instrArgs(args)
	if !ok {
		fmt.Fprintln(errOut, "mcm-hook instructions: the arguments are --file PATH and one of --write or --remove.")
		return 2
	}
	path := instrTarget(dir, file)
	fail := func(err error) int {
		fmt.Fprintf(errOut, "mcm-hook instructions: %s: %v.\n", path, err)
		return 1
	}
	was, err := readOrNone(path)
	if err != nil {
		return fail(err)
	}
	from, to, err := findBlock(was)
	if err != nil {
		return fail(err)
	}
	if remove {
		if from < 0 {
			fmt.Fprintf(out, "%s holds no mcm-engine block; nothing was changed.\n", path)
			return 0
		}
		now, _ := withoutBlock(was)
		if err := replaceFile(path, was, now); err != nil {
			return fail(err)
		}
		fmt.Fprintf(out, "Removed the mcm-engine block from %s.\n", path)
		return 0
	}
	now, err := withBlock(was)
	if err != nil {
		return fail(err)
	}
	if bytes.Equal(now, was) {
		fmt.Fprintf(out, "The mcm-engine block in %s is up to date.\n", path)
		return 0
	}
	if !write {
		fmt.Fprintf(out, "%s\n", instrBlockText())
		if from < 0 && bytes.Contains(was, []byte("add_rule")) {
			fmt.Fprintf(out, "%s already speaks of add_rule, so this is not offered. `mcm-hook instructions --write` adds it anyway.\n", path)
			return 0
		}
		what := "Add these lines to"
		if from >= 0 && to >= 0 {
			what = "Replace the older mcm-engine block with these lines in"
		}
		if !person {
			fmt.Fprintf(out, "Nothing was written. `mcm-hook instructions --write` adds these lines to %s.\n", path)
			return 0
		}
		fmt.Fprintf(errOut, "%s %s? [y/N] ", what, path)
		answer, _ := bufio.NewReader(in).ReadString('\n')
		if answer = strings.ToLower(strings.TrimSpace(answer)); answer != "y" && answer != "yes" {
			fmt.Fprintln(out, "Nothing was written.")
			return 0
		}
	}
	if err := replaceFile(path, was, now); err != nil {
		return fail(err)
	}
	fmt.Fprintf(out, "Wrote the mcm-engine block to %s. `mcm-hook instructions --remove` takes it out.\n", path)
	return 0
}
