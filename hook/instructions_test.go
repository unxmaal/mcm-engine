package main

import (
	"bytes"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

type instrRun struct {
	code     int
	out, err string
}

// instruct runs the command in dir; typed is what a person types, nil when nobody is there.
func instruct(dir string, typed *string, args ...string) instrRun {
	var out, errOut bytes.Buffer
	in, person := strings.NewReader(""), typed != nil
	if person {
		in = strings.NewReader(*typed)
	}
	code := instructTo(in, &out, &errOut, dir, person, args)
	return instrRun{code, out.String(), errOut.String()}
}

func typed(s string) *string { return &s }

func put(t *testing.T, path, text string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0o640); err != nil {
		t.Fatal(err)
	}
}

func get(t *testing.T, path string) string {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func names(t *testing.T, dir string) string {
	t.Helper()
	all, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	var out []string
	for _, e := range all {
		out = append(out, e.Name())
	}
	return strings.Join(out, " ")
}

func TestWithoutAYesNothingIsWrittenAndTheLinesAreShown(t *testing.T) {
	for name, who := range map[string]*string{"nobody": nil, "no": typed("n\n"), "enter": typed("\n"), "closed": typed(""), "other": typed("maybe\n")} {
		for _, before := range []string{"", "# Mine\n"} {
			dir := t.TempDir()
			if before != "" {
				put(t, filepath.Join(dir, "CLAUDE.md"), before)
			}
			was := names(t, dir)
			got := instruct(dir, who)
			if got.code != 0 || !strings.Contains(got.out, "add_rule") || !strings.Contains(got.out+got.err, "CLAUDE.md") {
				t.Errorf("%s: %+v", name, got)
			}
			if names(t, dir) != was || before != "" && get(t, filepath.Join(dir, "CLAUDE.md")) != before {
				t.Errorf("%s wrote something: %q", name, names(t, dir))
			}
		}
	}
}

func TestAYesOrWriteAddsTheBlockOnceAndKeepsTheRest(t *testing.T) {
	for _, before := range []string{"", "# Mine\n", "# Mine", "# Mine\n\n\n", "a\r\nb\r\n"} {
		for _, run := range []struct {
			who  *string
			args []string
		}{{typed("y\n"), nil}, {typed("YES\n"), nil}, {nil, []string{"--write"}}} {
			dir := t.TempDir()
			path := filepath.Join(dir, "CLAUDE.md")
			put(t, path, before)
			if got := instruct(dir, run.who, run.args...); got.code != 0 {
				t.Fatalf("%q: %+v", before, got)
			}
			after := get(t, path)
			if !strings.HasPrefix(after, before) || strings.Count(after, instrStart) != 1 || strings.Count(after, instrEnd) != 1 || !strings.Contains(after, "`add_rule`") {
				t.Errorf("%q became %q", before, after)
			}
			if strings.Contains(before, "\r\n") != strings.Contains(after, "\r\n") || strings.Contains(before, "\r\n") && strings.Count(after, "\n") != strings.Count(after, "\r\n") {
				t.Errorf("mixed line endings: %q", after)
			}
			if got := instruct(dir, nil, "--write"); got.code != 0 || get(t, path) != after || !strings.Contains(got.out, "up to date") {
				t.Errorf("the second run changed the file: %+v", got)
			}
			if got := instruct(dir, nil, "--remove"); got.code != 0 {
				t.Errorf("remove: %+v", got)
			}
			want := before
			if before == "# Mine" {
				want += "\n"
			}
			if before == "" {
				if names(t, dir) != "" {
					t.Errorf("an empty file is left: %q", names(t, dir))
				}
			} else if left := get(t, path); left != want {
				t.Errorf("after remove %q, want %q", left, want)
			}
			if strings.Contains(names(t, dir), "tmp") {
				t.Errorf("left behind: %s", names(t, dir))
			}
		}
	}
}

func TestAnOlderBlockIsUpdatedInPlace(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "CLAUDE.md")
	put(t, path, "top\n\n"+instrStart+"\nold words, add_rule\n"+instrEnd+"\nbottom")
	if got := instruct(dir, nil); got.code != 0 || !strings.Contains(get(t, path), "old words") {
		t.Fatalf("changed without a yes: %+v", got)
	}
	if got := instruct(dir, typed("y\n")); got.code != 0 {
		t.Fatalf("%+v", got)
	}
	after := get(t, path)
	if strings.Contains(after, "old words") || !strings.HasPrefix(after, "top\n\n"+instrStart) || !strings.HasSuffix(after, instrEnd+"\nbottom") {
		t.Errorf("%q", after)
	}
	if got := instruct(dir, nil, "--remove"); got.code != 0 || get(t, path) != "top\nbottom" {
		t.Errorf("remove: %+v %q", got, get(t, path))
	}
}

func TestBrokenMarkersAreRefusedAndNothingChanges(t *testing.T) {
	for _, text := range []string{instrStart + "\nx\n", "x\n" + instrEnd + "\n", instrEnd + "\n" + instrStart + "\n",
		instrStart + "\nmine\n" + instrStart + "\n" + instrEnd + "\n",
		instrStart + "\n" + instrEnd + "\n" + instrStart + "\n" + instrEnd + "\n"} {
		for _, args := range [][]string{nil, {"--write"}, {"--remove"}} {
			dir := t.TempDir()
			put(t, filepath.Join(dir, "CLAUDE.md"), text)
			if got := instruct(dir, typed("y\n"), args...); got.code != 1 || !strings.Contains(got.err, "marker") || get(t, filepath.Join(dir, "CLAUDE.md")) != text {
				t.Errorf("%q %v: %+v", text, args, got)
			}
		}
	}
}

func TestAFileThatAlreadySpeaksOfItIsNotOfferedMore(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "CLAUDE.md")
	put(t, path, "Call add_rule after a fix.\n")
	if got := instruct(dir, typed("y\n")); got.code != 0 || get(t, path) != "Call add_rule after a fix.\n" || !strings.Contains(got.out, "already") {
		t.Errorf("%+v", got)
	}
	if got := instruct(dir, nil, "--write"); got.code != 0 || !strings.Contains(get(t, path), instrStart) {
		t.Errorf("--write is explicit: %+v", got)
	}
}

func TestWhichFileIsTheTarget(t *testing.T) {
	dir := t.TempDir()
	put(t, filepath.Join(dir, "AGENTS.md"), "x\n")
	if instruct(dir, nil, "--write"); names(t, dir) != "AGENTS.md" {
		t.Errorf("an existing AGENTS.md is used: %s", names(t, dir))
	}
	put(t, filepath.Join(dir, "CLAUDE.md"), "y\n")
	if instruct(dir, nil, "--write"); !strings.Contains(get(t, filepath.Join(dir, "CLAUDE.md")), instrStart) {
		t.Error("CLAUDE.md comes first")
	}
	if got := instruct(dir, nil, "--file", "other.md", "--write"); got.code != 0 || !strings.Contains(get(t, filepath.Join(dir, "other.md")), instrStart) {
		t.Errorf("%+v", got)
	}
	if got := instruct(dir, nil, "--file", filepath.Join("no", "such", "x.md"), "--write"); got.code != 1 || got.err == "" {
		t.Errorf("a missing folder is an error, not a new folder: %+v", got)
	}
	for _, bad := range [][]string{{"--wat"}, {"--file"}, {"--write", "--remove"}, {"x"}} {
		if got := instruct(dir, nil, bad...); got.code != 2 || got.err == "" {
			t.Errorf("%v: %+v", bad, got)
		}
	}
	if got := instruct(t.TempDir(), nil, "--remove"); got.code != 0 || !strings.Contains(got.out, "nothing") {
		t.Errorf("remove with no file: %+v", got)
	}
}

func TestALinkStaysALinkAndTheModeIsKept(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("links and modes differ there")
	}
	dir := t.TempDir()
	real := filepath.Join(dir, "shared.md")
	put(t, real, "x\n")
	if err := os.Symlink("shared.md", filepath.Join(dir, "CLAUDE.md")); err != nil {
		t.Fatal(err)
	}
	if got := instruct(dir, nil, "--write"); got.code != 0 {
		t.Fatalf("%+v", got)
	}
	link, err := os.Lstat(filepath.Join(dir, "CLAUDE.md"))
	info, _ := os.Stat(real)
	if err != nil || link.Mode()&os.ModeSymlink == 0 || info.Mode().Perm() != 0o640 || !strings.Contains(get(t, real), instrStart) {
		t.Errorf("link %v mode %v", link.Mode(), info.Mode())
	}
}

func TestALinkToNothingIsLeftAlone(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("links differ there")
	}
	dir := t.TempDir()
	if err := os.Symlink("gone.md", filepath.Join(dir, "CLAUDE.md")); err != nil {
		t.Fatal(err)
	}
	got := instruct(dir, nil, "--file", "CLAUDE.md", "--write")
	if to, err := os.Readlink(filepath.Join(dir, "CLAUDE.md")); got.code != 1 || err != nil || to != "gone.md" {
		t.Errorf("%+v, link %q %v", got, to, err)
	}
}

func TestAFileChangedWhileWeAskedIsLeftAlone(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "CLAUDE.md")
	put(t, path, "x\n")
	var out, errOut bytes.Buffer
	in := readerFunc(func(p []byte) (int, error) { put(t, path, "x\nmore\n"); return copy(p, "y\n"), nil })
	if code := instructTo(in, &out, &errOut, dir, true, nil); code != 1 || get(t, path) != "x\nmore\n" {
		t.Errorf("exit %d, file %q, %s", code, get(t, path), errOut.String())
	}
}

type readerFunc func([]byte) (int, error)

func (f readerFunc) Read(p []byte) (int, error) { return f(p) }

func TestTheReadmeShowsTheSameBlockAndHelpNamesTheCommand(t *testing.T) {
	readme := strings.ReplaceAll(get(t, filepath.Join("..", "README.md")), "\r\n", "\n")
	if !strings.Contains(readme, "```markdown\n"+instrBlockText()+"```") {
		t.Error("the README's template is not the block the command adds")
	}
	if !strings.Contains(helpText, "  instructions ") {
		t.Error("the help does not list the command")
	}
}
