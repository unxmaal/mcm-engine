package main

import (
	"bytes"
	"context"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// The schedule (#404): an unattended run for the system's own scheduler, and the entry that scheduler takes.
// This file writes files and prints commands; it starts no program.

const (
	schedEveryDefault     = 6
	schedQuestionsDefault = 50
	schedMinutesDefault   = 10
	schedLabel            = "mcm-hook.ruminate"
	schedUnit             = "mcm-hook-ruminate"
	schedTask             = "mcm-hook ruminate"
	schedWhyMax           = 300
)

// schedHour is the seconds in an hour. Only a test of a real firing shortens it.
var schedHour = 3600

// schedSelf is the path of this program, as an entry names it.
var schedSelf = func() (string, error) {
	bin, err := os.Executable()
	if err != nil {
		return "", err
	}
	if real, lerr := filepath.EvalSymlinks(bin); lerr == nil {
		bin = real
	}
	return bin, nil
}

// schedKept are the settings a schedule keeps for its runs. The judge key is not one: a run reads it from the file.
var schedKept = []string{"RUMINATE_JUDGE_URL", "RUMINATE_JUDGE_MODEL", "RUMINATE_JUDGE_KEY_FILE", "RUMINATE_JUDGE_KEY_PLAIN_HTTP",
	"RUMINATE_JUDGE_LOCAL_HOSTS", "RUMINATE_JUDGE_MAX_TOKENS", "RUMINATE_JUDGE_TIMEOUT", "RUMINATE_BATCH", "RUMINATE_MAX_FAILURES",
	"SERVER_TIMEOUT_S", "RUMINATE_JUDGE_BODY", "RUMINATE_JUDGE_MODEL_HEADER"}

type rumSchedule struct {
	EveryHours int               `json:"every_hours"`
	Judge      string            `json:"judge"`
	Questions  int               `json:"questions"`
	MaxMinutes int               `json:"max_minutes"`
	Project    string            `json:"project,omitempty"`
	Settings   map[string]string `json:"settings"`
}

// rumState is the one line an unattended run leaves: this firing, the problem it is stuck on, and the last good run.
type rumState struct {
	At           string `json:"at"`
	Outcome      string `json:"outcome"`
	Why          string `json:"why,omitempty"`
	Problem      string `json:"problem,omitempty"`
	ProblemSince string `json:"problem_since,omitempty"`
	ProblemCount int    `json:"problem_count,omitempty"`
	LastRan      string `json:"last_ran,omitempty"`
	RunID        string `json:"run_id,omitempty"`
	Judge        string `json:"judge,omitempty"`
	Asked        int    `json:"asked"`
	Yes          int    `json:"yes"`
	Written      int    `json:"written"`
	Related      int    `json:"related"`
	Stopped      string `json:"stopped,omitempty"`
	// AnsweredBy is the model that gave the last answers any run got; AnsweredByWas is the one before it, set when
	// the last run that named a model named another.
	AnsweredBy    string `json:"answered_by,omitempty"`
	AnsweredByWas string `json:"answered_by_was,omitempty"`
}

type schedFile struct {
	path, body string
}

type schedPlan struct {
	files   []schedFile
	on, off string
	note    string
}

type schedDirs struct {
	home, config, uid string
}

func scheduleDirs() schedDirs {
	home, _ := os.UserHomeDir()
	config, _ := os.UserConfigDir()
	return schedDirs{home: home, config: config, uid: strconv.Itoa(os.Getuid())}
}

func schedPaths() (schedule, state string, err error) {
	file, err := defaultServerFile()
	if err != nil {
		return "", "", err
	}
	dir := filepath.Dir(file)
	return filepath.Join(dir, "ruminate-schedule.json"), filepath.Join(dir, "ruminate-state.json"), nil
}

func xmlText(s string) string {
	var b bytes.Buffer
	xml.EscapeText(&b, []byte(s))
	return b.String()
}

// schedulePlan is the entry one system's scheduler takes for a run every so many hours, and how to turn it on and off.
func schedulePlan(system, bin string, every int, dirs schedDirs) (schedPlan, error) {
	if every < 1 || every > 24 || 24%every != 0 {
		return schedPlan{}, errors.New("--every is a number of hours that divides a day: 1h, 2h, 3h, 4h, 6h, 8h, 12h or 24h")
	}
	if !filepath.IsAbs(bin) && !(system == "windows" && len(bin) > 2 && bin[1] == ':') {
		return schedPlan{}, errors.New("the path of this program is not known in full")
	}
	if strings.ContainsAny(bin, "\"%\n\r") {
		return schedPlan{}, errors.New("the path of this program has a quote, a percent sign or a line break in it, which a scheduler entry cannot carry safely; move the program")
	}
	seconds := every * schedHour
	command := `"` + bin + `" ruminate run --unattended`
	switch system {
	case "darwin":
		path := filepath.Join(dirs.home, "Library", "LaunchAgents", schedLabel+".plist")
		body := `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>` + schedLabel + `</string>
	<key>ProgramArguments</key>
	<array>
		<string>` + xmlText(bin) + `</string>
		<string>ruminate</string>
		<string>run</string>
		<string>--unattended</string>
	</array>
	<key>StartInterval</key>
	<integer>` + strconv.Itoa(seconds) + `</integer>
	<key>ProcessType</key>
	<string>Background</string>
	<key>StandardOutPath</key>
	<string>/dev/null</string>
	<key>StandardErrorPath</key>
	<string>/dev/null</string>
</dict>
</plist>
`
		return schedPlan{files: []schedFile{{path, body}},
			on:   `launchctl bootstrap gui/` + dirs.uid + ` "` + path + `"`,
			off:  `launchctl bootout gui/` + dirs.uid + `/` + schedLabel,
			note: "launchd loads the file by itself at the next login; the command starts it now."}, nil
	case "linux":
		dir := filepath.Join(dirs.config, "systemd", "user")
		service := "[Unit]\nDescription=mcm-hook ruminate run --unattended\n\n[Service]\nType=oneshot\nExecStart=" + command + "\n"
		timer := "[Unit]\nDescription=mcm-hook ruminate, every " + strconv.Itoa(every) + " hours\n\n[Timer]\nOnStartupSec=" + strconv.Itoa(schedHour/4) + "\nOnUnitActiveSec=" +
			strconv.Itoa(seconds) + "\n\n[Install]\nWantedBy=timers.target\n"
		return schedPlan{files: []schedFile{{filepath.Join(dir, schedUnit+".service"), service}, {filepath.Join(dir, schedUnit+".timer"), timer}},
			on:   "systemctl --user daemon-reload && systemctl --user enable --now " + schedUnit + ".timer",
			off:  "systemctl --user disable --now " + schedUnit + ".timer",
			note: "Nothing fires until the command is run. Without systemd, `--print --os cron` gives a crontab line."}, nil
	case "cron":
		when := "17 */" + strconv.Itoa(every) + " * * * "
		if every == 24 {
			when = "17 3 * * * "
		}
		return schedPlan{on: when + command, off: "take that line out with `crontab -e`",
			note: "Add the line with `crontab -e`. This program does not edit a crontab."}, nil
	case "windows":
		path := filepath.Join(dirs.config, "mcm-hook", "ruminate-task.xml")
		body := `<?xml version="1.0"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>mcm-hook ruminate run --unattended</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>PT` + strconv.Itoa(every) + `H</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>2026-01-01T03:17:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>
  </Settings>
  <Actions>
    <Exec>
      <Command>` + xmlText(bin) + `</Command>
      <Arguments>ruminate run --unattended</Arguments>
    </Exec>
  </Actions>
</Task>
`
		return schedPlan{files: []schedFile{{path, body}},
			on:   `schtasks /Create /TN "` + schedTask + `" /XML "` + path + `" /F`,
			off:  `schtasks /Delete /TN "` + schedTask + `" /F`,
			note: "Nothing fires until the command is run. Windows has no folder of yours that Task Scheduler reads, so the file is kept beside the pairing."}, nil
	}
	return schedPlan{}, fmt.Errorf("no scheduler is known for %s: --os is one of darwin, linux, cron, windows", system)
}

func rumScheduleCmd(e rumIO, flags map[string]string) int {
	_, print := flags["--print"]
	_, install := flags["--install"]
	_, remove := flags["--remove"]
	system, named := flags["--os"]
	if !named {
		system = runtime.GOOS
	}
	every := schedEveryDefault
	if text, given := flags["--every"]; given {
		n, err := strconv.Atoi(strings.TrimSuffix(text, "h"))
		if err != nil || !strings.HasSuffix(text, "h") {
			n = 0
		}
		every = n
	}
	questions, ok1 := rumCount(flags, "--questions", 1<<30)
	minutes, ok2 := rumCount(flags, "--max-minutes", 7*24*60)
	mode := flags["--judge"]
	if mode == "" {
		mode = "local"
	}
	one := 0
	for _, on := range []bool{print, install, remove} {
		if on {
			one++
		}
	}
	if one != 1 || !ok1 || !ok2 || !judgeModes[mode] || (named && !print) {
		fmt.Fprintln(e.err, rumUsageText)
		return rumUsage
	}
	bin, err := schedSelf()
	if err != nil {
		e.say("the path of this program is not known, so no entry can name it")
		return rumServer
	}
	kept, state, err := schedPaths()
	if err != nil {
		e.say("%s", err)
		return rumNoLock
	}
	plan, err := schedulePlan(system, bin, every, scheduleDirs())
	if err != nil {
		e.say("%s", err)
		return rumUsage
	}
	if remove {
		for _, f := range append(plan.files, schedFile{path: kept}) {
			if err := os.Remove(f.path); err == nil {
				fmt.Fprintf(e.out, "removed %s\n", f.path)
			} else if !os.IsNotExist(err) {
				e.say("%s could not be removed", f.path)
				return rumServer
			}
		}
		fmt.Fprintf(e.out, "To stop the scheduler firing it now:\n  %s\nThe state line %s is left.\n", plan.off, state)
		return rumDone
	}
	if mode != "none" {
		if settingValue("RUMINATE_JUDGE_KEY") != "" && strings.TrimSpace(settingValue("RUMINATE_JUDGE_KEY_FILE")) == "" {
			e.say("the judge key is in the environment, and a scheduled run does not read it there. Put it on the first line of a file only you can read and name the file in MCM_RUMINATE_JUDGE_KEY_FILE. Nothing was scheduled")
			return rumJudgeConf
		}
		if _, err := makeJudge(mode); err != nil {
			e.say("%s. Nothing was scheduled", strings.TrimSuffix(err.Error(), "."))
			return rumJudgeConf
		}
	}
	if questions == 0 {
		questions = schedQuestionsDefault
	}
	if minutes == 0 {
		minutes = schedMinutesDefault
	}
	sched := rumSchedule{EveryHours: every, Judge: mode, Questions: questions, MaxMinutes: minutes, Project: flags["--project"],
		Settings: map[string]string{}}
	for _, name := range schedKept {
		if v := settingValue(name); v != "" {
			sched.Settings[name] = v
		}
	}
	raw, _ := json.MarshalIndent(sched, "", "  ")
	raw = append(raw, '\n')
	shown := raw
	if _, has := sched.Settings["RUMINATE_JUDGE_BODY"]; has {
		hidden := sched
		hidden.Settings = map[string]string{}
		for k, v := range sched.Settings {
			hidden.Settings[k] = v
		}
		hidden.Settings["RUMINATE_JUDGE_BODY"] = "(kept for the scheduled run, not shown)"
		shown, _ = json.MarshalIndent(hidden, "", "  ")
		shown = append(shown, '\n')
	}
	if print {
		for _, f := range plan.files {
			fmt.Fprintf(e.out, "# %s\n%s\n", f.path, f.body)
		}
		how := "# to turn it on"
		if system == "cron" {
			how = "# the crontab line"
		}
		fmt.Fprintf(e.out, "%s:\n%s\n# to turn it off:\n%s\n# %s\n\n# the settings a scheduled run reads, %s (the judge key is never among them):\n%s", how, plan.on,
			plan.off, plan.note, kept, shown)
		if system != runtime.GOOS {
			fmt.Fprintf(e.out, "# The paths are this machine's; print it on the %s machine itself to use it.\n", system)
		}
		fmt.Fprintln(e.out, "# Nothing was written. --install writes the files above and starts nothing.")
		return rumDone
	}
	if len(plan.files) == 0 {
		e.say("cron has no file of yours for this program to write; `mcm-hook ruminate schedule --print --os cron` gives the line")
		return rumUsage
	}
	if _, err := rumLockPath(); err != nil {
		e.say("%s", err)
		return rumNoLock
	}
	for _, f := range plan.files {
		if info, err := os.Lstat(f.path); err == nil && !info.Mode().IsRegular() {
			e.say("%s is there and is not a plain file; nothing was written", f.path)
			return rumServer
		}
	}
	for _, f := range append(plan.files, schedFile{kept, string(raw)}) {
		if !writeAtomic(f.path, []byte(f.body)) {
			e.say("%s could not be written", f.path)
			return rumServer
		}
		fmt.Fprintf(e.out, "wrote %s\n", f.path)
	}
	fmt.Fprintf(e.out, "Every %d hours: at most %d questions and %d minutes a firing, judge %s.\n%s\nTo turn it on now:\n  %s\n`mcm-hook status` shows what the last firing did.\n",
		every, questions, minutes, mode, plan.note, plan.on)
	return rumDone
}

func readSchedule() (rumSchedule, bool) {
	var s rumSchedule
	kept, _, err := schedPaths()
	if err != nil {
		return s, false
	}
	raw, err := os.ReadFile(kept)
	if err != nil || json.Unmarshal(raw, &s) != nil {
		return rumSchedule{}, false
	}
	return s, true
}

func readRumState() (rumState, bool) {
	var s rumState
	_, state, err := schedPaths()
	if err != nil {
		return s, false
	}
	raw, err := os.ReadFile(state)
	if err != nil || json.Unmarshal(raw, &s) != nil {
		return rumState{}, false
	}
	return s, true
}

// rumUnattended is one firing by a scheduler: it says nothing unless a problem is new, never runs past its bounds,
// and leaves the state line. A problem that repeats is counted there and not said again.
func rumUnattended(ctx context.Context, e rumIO, flags map[string]string) int {
	if _, asJSON := flags["--json"]; asJSON || flags["--run"] != "" {
		fmt.Fprintln(e.err, rumUsageText)
		return rumUsage
	}
	sched, scheduled := readSchedule()
	run := map[string]string{}
	for k, v := range flags {
		run[k] = v
	}
	delete(run, "--unattended")
	fill := func(name, kept string, standard int) {
		if _, given := run[name]; given {
			return
		}
		if n, err := strconv.Atoi(kept); err == nil && n > 0 {
			run[name] = kept
		} else if standard > 0 {
			run[name] = strconv.Itoa(standard)
		}
	}
	fill("--questions", strconv.Itoa(sched.Questions), schedQuestionsDefault)
	fill("--max-minutes", strconv.Itoa(sched.MaxMinutes), schedMinutesDefault)
	if _, given := run["--judge"]; !given && scheduled && sched.Judge != "" {
		run["--judge"] = sched.Judge
	}
	if _, given := run["--project"]; !given && sched.Project != "" {
		run["--project"] = sched.Project
	}
	oldKept, oldHidden := settingKept, settingHidden
	settingKept, settingHidden = map[string]string{}, map[string]bool{"RUMINATE_JUDGE_KEY": true}
	defer func() { settingKept, settingHidden = oldKept, oldHidden }()
	for _, name := range schedKept {
		if v, ok := sched.Settings[name]; ok {
			settingKept[name] = v
		}
	}
	var said bytes.Buffer
	quiet := rumIO{io.Discard, &said}
	var tally rumTally
	code, problem := 0, ""
	if _, err := serverSettings(); err != nil {
		code, problem = rumServer, "no_server"
		quiet.say("no server is set for this user (%s): pair this machine with `mcm-hook pair`", strings.TrimSuffix(err.Error(), "."))
	} else {
		code = rumRunTo(ctx, quiet, run, &tally)
	}
	if code == rumUsage {
		e.err.Write(said.Bytes())
		return code
	}
	now := rumNow().UTC().Format(time.RFC3339)
	state, _ := readRumState()
	state.At, state.Why = now, ""
	// A change of model is looked for against the last model any run named; a run that names none leaves it alone.
	changedFrom, changedTo := "", ""
	if len(tally.seq) > 0 {
		last := state.AnsweredBy
		for _, m := range tally.seq {
			if last != "" && m != last && changedFrom == "" {
				changedFrom, changedTo = last, m
			}
			last = m
		}
		state.AnsweredBy, state.AnsweredByWas = last, changedFrom
	}
	switch code {
	case rumDone:
		state.Outcome = "ran"
		state.LastRan, state.RunID, state.Judge, state.Stopped = now, tally.RunID, tally.Judge, tally.Stopped
		state.Asked, state.Yes, state.Written, state.Related = tally.Asked, tally.Yes, tally.Written, tally.Related
	case rumBusy:
		state.Outcome = "busy"
	case rumInterrupted:
		state.Outcome = "interrupted"
	case rumJudgeConf:
		state.Outcome, problem = "refused", "judge_settings"
	case rumJudgeFailed:
		state.Outcome, problem = "failed", "judge_failed"
	case rumNoLock:
		state.Outcome, problem = "failed", "no_lock"
	default:
		state.Outcome = "failed"
		if problem == "" {
			problem = "server"
		} else {
			state.Outcome = "refused"
		}
	}
	lines := strings.Split(strings.TrimSpace(said.String()), "\n")
	why := strings.TrimPrefix(lines[len(lines)-1], "mcm-hook ruminate: ")
	if len(why) > schedWhyMax {
		why = why[:schedWhyMax]
	}
	fresh := problem != "" && problem != state.Problem
	switch {
	case problem == "" && (code == rumDone || state.Problem == ""):
		state.Problem, state.ProblemSince, state.ProblemCount = "", "", 0
	case problem == "":
		// Busy or stopped by a signal: the problem it was stuck on is neither cleared nor counted.
	case fresh:
		state.Problem, state.ProblemSince, state.ProblemCount, state.Why = problem, now, 1, why
	default:
		state.ProblemCount++
		state.Why = why
	}
	_, path, err := schedPaths()
	raw, _ := json.Marshal(state)
	if err != nil || !writeAtomic(path, append(raw, '\n')) {
		e.say("the state of this scheduled run could not be kept, so `mcm-hook status` cannot show it: %s", why)
		return rumServer
	}
	if changedFrom != "" {
		e.say("the answering model changed from %s to %s. Answers are kept with the model that gave them; this is said once, and `mcm-hook status` shows it until the next run", changedFrom, changedTo)
	}
	if fresh {
		e.say("the scheduled run could not go on: %s. This is said once; `mcm-hook status` shows it until a run gets through", strings.TrimSuffix(why, "."))
		return code
	}
	return rumDone
}

// rumStateLines is what status says of scheduled rumination: nothing when it was never scheduled and never fired.
func rumStateLines() (*rumState, []string) {
	state, fired := readRumState()
	sched, scheduled := readSchedule()
	if !fired && !scheduled {
		return nil, nil
	}
	var lines []string
	switch {
	case !fired:
		return nil, []string{fmt.Sprintf("scheduled rumination: scheduled every %d hours; it has not fired yet", sched.EveryHours)}
	case state.Problem != "":
		lines = append(lines, fmt.Sprintf("scheduled rumination: could not run %d times since %s: %s", state.ProblemCount, state.ProblemSince, state.Why))
	case state.LastRan != "":
		line := fmt.Sprintf("scheduled rumination: last ran %s, asked %d, wrote %d fixes and %d related links", state.LastRan, state.Asked, state.Written, state.Related)
		if state.Stopped != "" {
			line += " (stopped at its bound: " + state.Stopped + ")"
		}
		lines = append(lines, line)
	default:
		lines = append(lines, fmt.Sprintf("scheduled rumination: fired %s and did not run (%s)", state.At, state.Outcome))
	}
	if state.AnsweredByWas != "" && state.AnsweredBy != "" {
		lines = append(lines, fmt.Sprintf("scheduled rumination: the answering model changed from %s to %s since the run before", state.AnsweredByWas, state.AnsweredBy))
	}
	if at, err := time.Parse(time.RFC3339, state.At); err == nil && scheduled && sched.EveryHours > 0 &&
		rumNow().Sub(at) > 2*time.Duration(sched.EveryHours)*time.Hour {
		lines = append(lines, fmt.Sprintf("scheduled rumination: has not fired since %s, though it is scheduled every %d hours", state.At, sched.EveryHours))
	}
	return &state, lines
}
