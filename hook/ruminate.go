package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// What `mcm-hook ruminate` exits with, one code for each way of stopping.
const (
	rumDone        = 0
	rumServer      = 1
	rumUsage       = 2
	rumJudgeConf   = 3
	rumJudgeFailed = 4
	rumInterrupted = 5
	rumBusy        = 6
	rumNoLock      = 7
)

const (
	rumAttempts     = 3
	rumGrace        = 30 * time.Second
	rumBackoffMax   = 30 * time.Second
	rumFailuresMax  = 100
	rumBatchDefault = 10
	rumUsageText    = `usage: mcm-hook ruminate run [--judge local|hosted|none] [--limit N] [--project P] [--run ID] [--batch N] [--questions N] [--max-minutes N] [--unattended] [--json]
       mcm-hook ruminate schedule --print|--install|--remove [--every 6h] [--judge local|hosted|none] [--questions N] [--max-minutes N] [--project P] [--os darwin|linux|cron|windows]
       mcm-hook ruminate report [--judge none|local|hosted] [--limit N] [--project P] [--days N] [--as-of YYYY-MM-DD] [--json]
       mcm-hook ruminate survey [--project P] [--json]
       mcm-hook ruminate links [--settle] [--json]
       mcm-hook ruminate recall [--pairs N] [--json]
       mcm-hook ruminate undo --run ID [--json]
The judge is named by MCM_RUMINATE_JUDGE_URL and MCM_RUMINATE_JUDGE_MODEL; its key by MCM_RUMINATE_JUDGE_KEY or MCM_RUMINATE_JUDGE_KEY_FILE, never by an argument.`
)

var (
	rumNow     = time.Now
	rumBackoff = time.Second
	// rumSleep waits between attempts; it returns early when the run is stopped.
	rumSleep = func(ctx context.Context, d time.Duration) {
		t := time.NewTimer(d)
		defer t.Stop()
		select {
		case <-ctx.Done():
		case <-t.C:
		}
	}
)

type rumIO struct {
	out, err io.Writer
}

func (e rumIO) say(format string, a ...any) {
	fmt.Fprintf(e.err, "mcm-hook ruminate: "+format+"\n", a...)
}

// rumFlags reads the flags a command takes; takes maps a flag to whether a value follows. A value is never echoed.
func rumFlags(args []string, takes map[string]bool) (map[string]string, bool) {
	got := map[string]string{}
	for i := 0; i < len(args); i++ {
		value, known := takes[args[i]]
		if _, twice := got[args[i]]; !known || twice {
			return nil, false
		}
		if !value {
			got[args[i]] = "1"
			continue
		}
		if i+1 >= len(args) || args[i+1] == "" {
			return nil, false
		}
		got[args[i]] = args[i+1]
		i++
	}
	return got, true
}

func rumCount(flags map[string]string, name string, max int) (int, bool) {
	text, given := flags[name]
	if !given {
		return 0, true
	}
	n, err := strconv.Atoi(text)
	return n, err == nil && n >= 1 && n <= max
}

var errLockHeld = errors.New("another run holds the lock")

// rumLockPath is the lock in this user's own config directory, the one a pairing lives in. There is no shared fallback.
func rumLockPath() (string, error) {
	file, err := defaultServerFile()
	if err != nil {
		return "", errors.New("this user has no config directory (HOME is not set), and the lock is not kept anywhere shared")
	}
	dir := filepath.Dir(file)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", fmt.Errorf("%s cannot be made", dir)
	}
	if info, err := os.Lstat(dir); err != nil || !info.IsDir() {
		return "", fmt.Errorf("%s is not a directory of this user's", dir)
	}
	if err := keptPrivate(dir, true); err != nil {
		return "", fmt.Errorf("%s cannot be kept to this user", dir)
	}
	return filepath.Join(dir, "ruminate.lock"), nil
}

// rumWait is how long to wait after so many failures in a row: doubling, never past the cap, never zero or less.
func rumWait(streak int) time.Duration {
	wait := rumBackoffMax
	if streak >= 1 && streak <= 20 {
		wait = rumBackoff << (streak - 1)
	}
	if wait <= 0 || wait > rumBackoffMax {
		wait = rumBackoffMax
	}
	return wait
}

type rumFault struct {
	code int
	text string
}

type rumServerLink struct {
	up  *upstream
	say func(string, ...any)
}

// rumPieces is how many times one call is sent while the server says it is still working on it (#440).
var rumPieces = 5000

func rumLink(e rumIO) (*rumServerLink, *rumFault) {
	timeout, err := callTimeout()
	if err != nil {
		return nil, &rumFault{rumUsage, err.Error()}
	}
	conf, err := serverSettings()
	if err != nil {
		return nil, &rumFault{rumServer, err.Error()}
	}
	up, err := newUpstream(conf, timeout)
	if err != nil {
		return nil, &rumFault{rumServer, err.Error()}
	}
	up.max = eventMax
	if note := ignoredNote(conf); note != "" {
		fmt.Fprintln(e.err, "mcm-hook: "+note)
	}
	return &rumServerLink{up, e.say}, nil
}

// call carries one call to its end: a server out of time for it says it is still working, and the same call sent
// again goes on from there, under the run the first reply named.
func (l *rumServerLink) call(ctx context.Context, name string, args any, into any) (json.RawMessage, *rumFault) {
	for piece := 1; piece <= rumPieces; piece++ {
		raw, fault := l.once(ctx, name, args)
		if fault != nil {
			return nil, fault
		}
		var part struct {
			Working json.RawMessage `json:"working"`
			RunID   string          `json:"run_id"`
		}
		if json.Unmarshal(raw, &part) != nil || len(part.Working) == 0 || string(part.Working) == "null" {
			if into != nil && json.Unmarshal(raw, into) != nil {
				return nil, &rumFault{rumServer, "the server's reply to " + name + " is not the object this client reads; it may be older than this client"}
			}
			return raw, nil
		}
		if piece == 1 {
			l.say("the server is still working on %s; asking again until it is done", name)
		}
		if named, ok := args.(map[string]any); ok && named["run_id"] == "" && part.RunID != "" {
			named["run_id"] = part.RunID
		}
	}
	return nil, &rumFault{rumServer, fmt.Sprintf("the server was still working on %s after %d calls", name, rumPieces)}
}

// once makes one call with the server's deadline, again after a pause when the link failed, and reads the reply as
// an object. A refusal by name and a reply that is not an object both end the command.
func (l *rumServerLink) once(ctx context.Context, name string, args any) (json.RawMessage, *rumFault) {
	body, err := json.Marshal(args)
	if err != nil {
		return nil, &rumFault{rumServer, "the call could not be written"}
	}
	var last string
	for attempt := 1; attempt <= rumAttempts; attempt++ {
		if ctx.Err() != nil {
			return nil, &rumFault{rumInterrupted, "stopped"}
		}
		res, fault, cerr := l.up.call(ctx, name, body)
		text := ""
		if len(res.Content) > 0 {
			text = strings.TrimPrefix(res.Content[0].Text, "mcm-hook: ")
		}
		switch {
		case fault == noSuchTool:
			return nil, &rumFault{rumServer, "the server has no " + name + " capability; it is older than this client"}
		case fault == linkFailed && cerr == errMCP:
			return nil, &rumFault{rumServer, text}
		case fault == linkFailed:
			if ctx.Err() != nil {
				return nil, &rumFault{rumInterrupted, "stopped"}
			}
			last = text
			if attempt < rumAttempts {
				rumSleep(ctx, rumBackoff*time.Duration(1<<(attempt-1)))
			}
			continue
		case res.IsError:
			return nil, &rumFault{rumServer, text}
		}
		var refusal struct {
			Error  string `json:"error"`
			Detail string `json:"detail"`
		}
		raw := json.RawMessage(text)
		if json.Unmarshal(raw, &refusal) != nil {
			return nil, &rumFault{rumServer, "the server's reply to " + name + " is not the object this client reads; it may be older than this client"}
		}
		if refusal.Error != "" {
			return nil, &rumFault{rumServer, "the server refused " + name + " (" + refusal.Error + "): " + refusal.Detail}
		}
		return raw, nil
	}
	return nil, &rumFault{rumServer, fmt.Sprintf("%s (%d attempts)", last, rumAttempts)}
}

func rumEnd(e rumIO, f *rumFault) int {
	if f.code == rumInterrupted {
		e.say("stopped on a signal")
	} else {
		e.say("%s", strings.TrimSuffix(f.text, "."))
	}
	return f.code
}

type rumQuestion struct {
	Source    string `json:"source"`
	Target    string `json:"target"`
	User      string `json:"user"`
	SourceRev string `json:"source_rev"`
	TargetRev string `json:"target_rev"`
}

type rumAnswer struct {
	Source     string `json:"source"`
	Target     string `json:"target"`
	SourceRev  string `json:"source_rev"`
	TargetRev  string `json:"target_rev"`
	Verdict    string `json:"verdict"`
	AnsweredBy string `json:"answered_by,omitempty"`
}

type rumTally struct {
	RunID    string         `json:"run_id"`
	Judge    string         `json:"judge"`
	Asked    int            `json:"asked"`
	Yes      int            `json:"yes"`
	No       int            `json:"no"`
	Unclear  int            `json:"unclear"`
	Failed   int            `json:"failed"`
	Written  int            `json:"written"`
	Recorded int            `json:"recorded"`
	Refused  map[string]int `json:"refused"`
	Related  int            `json:"related"`
	Waiting  int            `json:"waiting"`
	Stopped  string         `json:"stopped"`
	// Models are the models that answered, once each in the order first seen; seq is every change of model.
	Models []string `json:"answered_by,omitempty"`
	seq    []string
}

// see keeps the model that gave an answer, when the reply named one.
func (t *rumTally) see(model string) {
	if model == "" {
		return
	}
	known := false
	for _, m := range t.Models {
		known = known || m == model
	}
	if !known {
		t.Models = append(t.Models, model)
	}
	if len(t.seq) == 0 || t.seq[len(t.seq)-1] != model {
		t.seq = append(t.seq, model)
	}
}

// asker puts questions to the judge one at a time and keeps the failures in a row; it is shared by run and report.
type asker struct {
	j       *judge
	e       rumIO
	max     int
	streak  int
	why     string
	stopped string
	// model is the one that gave the answer last asked for; empty when the reply named none or was not an answer.
	model string
}

func newAsker(j *judge, e rumIO) *asker {
	max := int(judgeAmount(settingValue("RUMINATE_MAX_FAILURES"), 3))
	if max < 1 {
		max = 3
	}
	if max > rumFailuresMax {
		max = rumFailuresMax
	}
	return &asker{j: j, e: e, max: max}
}

// ask is yes, no, unclear or failed; nothing when the run was stopped while the model was thinking.
func (a *asker) ask(ctx context.Context, system, user string) string {
	a.model = ""
	reply, err := a.j.exchange(ctx, system, user)
	if ctx.Err() != nil {
		a.stopped = "interrupted"
		return ""
	}
	if err == nil {
		if said := judgeVerdict(reply.Text); said != "failed" {
			a.streak, a.model = 0, reply.Model
			return said
		}
		err = errors.New("the judge answered with nothing")
	}
	a.streak++
	a.why = err.Error()
	if a.streak >= a.max {
		a.stopped = "judge_failed"
		return "failed"
	}
	rumSleep(ctx, rumWait(a.streak))
	if ctx.Err() != nil {
		a.stopped = "interrupted"
	}
	return "failed"
}

func (a *asker) explain() {
	switch a.stopped {
	case "judge_failed":
		a.e.say("stopped: the judge failed %d times in a row (%s). What it answered is stored; the rest waits for the next run", a.streak, a.why)
	case "interrupted":
		a.e.say("stopped on a signal. What the judge answered is stored; the rest waits for the next run")
	}
}

func (a *asker) code() int {
	switch a.stopped {
	case "judge_failed":
		return rumJudgeFailed
	case "interrupted":
		return rumInterrupted
	}
	return rumDone
}

func rumJudge(e rumIO, mode string) (*judge, string, bool) {
	if !judgeModes[mode] {
		e.say("the judge is one of none, local, hosted")
		return nil, "", false
	}
	if mode == "none" {
		return nil, "none", true
	}
	j, err := makeJudge(mode)
	if err != nil {
		e.say("%s. Nothing was asked of the server", strings.TrimSuffix(err.Error(), "."))
		return nil, "", false
	}
	if j.noted {
		e.say("judge local: %s is taken as local because MCM_RUMINATE_JUDGE_LOCAL_HOSTS names it; its address was not checked", j.host)
	}
	return j, j.identity, true
}

func rumRun(ctx context.Context, e rumIO, flags map[string]string) int {
	if _, unattended := flags["--unattended"]; unattended {
		return rumUnattended(ctx, e, flags)
	}
	return rumRunTo(ctx, e, flags, &rumTally{})
}

// rumRunTo is one run; tally is what it did, also when it ended early.
func rumRunTo(ctx context.Context, e rumIO, flags map[string]string, tally *rumTally) int {
	mode := flags["--judge"]
	if mode == "" {
		mode = "local"
	}
	limit, ok1 := rumCount(flags, "--limit", 1<<30)
	batch, ok2 := rumCount(flags, "--batch", 1<<20)
	questions, ok3 := rumCount(flags, "--questions", 1<<30)
	minutes, ok4 := rumCount(flags, "--max-minutes", 7*24*60)
	if !ok1 || !ok2 || !ok3 || !ok4 || !judgeModes[mode] {
		fmt.Fprintln(e.err, rumUsageText)
		return rumUsage
	}
	until := rumNow().Add(time.Duration(minutes) * time.Minute)
	if batch == 0 {
		batch = int(judgeAmount(settingValue("RUMINATE_BATCH"), rumBatchDefault))
	}
	j, identity, ok := rumJudge(e, mode)
	if !ok {
		return rumJudgeConf
	}
	lock, err := rumLockPath()
	if err != nil {
		e.say("the lock cannot be taken: %s. Nothing was asked of the server", err)
		return rumNoLock
	}
	release, err := takeRunLock(lock)
	if err == errLockHeld {
		e.say("another run on this machine holds %s. Nothing was asked of the server", lock)
		return rumBusy
	}
	if err != nil {
		e.say("the lock %s cannot be taken (%s). No other run is known to hold it. Nothing was asked of the server", lock, err)
		return rumNoLock
	}
	defer release()
	link, fault := rumLink(e)
	if fault != nil {
		return rumEnd(e, fault)
	}
	asked := newAsker(j, e)
	*tally = rumTally{RunID: flags["--run"], Judge: identity, Refused: map[string]int{}}
	_, asJSON := flags["--json"]
	named := false
	name := func(id string) {
		if id == "" || named {
			return
		}
		named, tally.RunID = true, id
		to := e.out
		if asJSON {
			to = e.err
		}
		fmt.Fprintf(to, "Run %s, judge %s\n", id, identity)
	}
	seen, targets := map[string]bool{}, map[string]bool{}
	full := false
	for mode != "none" && asked.stopped == "" && !full {
		var got struct {
			RunID       string        `json:"run_id"`
			QuestionRev string        `json:"question_rev"`
			System      string        `json:"system"`
			Questions   []rumQuestion `json:"questions"`
			More        bool          `json:"more"`
		}
		args := map[string]any{"judge": identity, "limit": batch, "project": flags["--project"], "run_id": tally.RunID}
		if _, fault := link.call(ctx, "ruminate_questions", args, &got); fault != nil {
			return rumEnd(e, fault)
		}
		name(got.RunID)
		var answers []rumAnswer
		fresh := 0
		for _, q := range got.Questions {
			key := strings.Join([]string{q.Source, q.Target, q.SourceRev, q.TargetRev}, "\x00")
			if seen[key] {
				continue
			}
			if limit > 0 && !targets[q.Target] && len(targets) >= limit {
				full = true
				break
			}
			// The bounds of one firing (#404): what is answered so far is posted, the rest waits for the next run.
			if questions > 0 && tally.Asked >= questions {
				full, tally.Stopped = true, "questions"
				break
			}
			if minutes > 0 && !rumNow().Before(until) {
				full, tally.Stopped = true, "time"
				break
			}
			seen[key], targets[q.Target] = true, true
			fresh++
			said := asked.ask(ctx, got.System, q.User)
			if said == "" {
				break
			}
			answers = append(answers, rumAnswer{q.Source, q.Target, q.SourceRev, q.TargetRev, said, asked.model})
			tally.see(asked.model)
			tally.Asked++
			switch said {
			case "yes":
				tally.Yes++
			case "no":
				tally.No++
			case "unclear":
				tally.Unclear++
			default:
				tally.Failed++
			}
			if asked.stopped != "" {
				break
			}
		}
		if len(answers) > 0 {
			post := ctx
			if asked.stopped == "interrupted" {
				var cancel context.CancelFunc
				post, cancel = context.WithTimeout(context.Background(), rumGrace)
				defer cancel()
			}
			var wrote struct {
				RunID    string         `json:"run_id"`
				Written  int            `json:"written"`
				Recorded int            `json:"recorded"`
				Refused  map[string]int `json:"refused"`
			}
			args := map[string]any{"judge": identity, "answers": answers, "question_rev": got.QuestionRev,
				"run_id": tally.RunID, "project": flags["--project"]}
			if _, fault := link.call(post, "ruminate_answers", args, &wrote); fault != nil {
				e.say("%d answers were not stored; the next run asks them again", len(answers))
				return rumEnd(e, fault)
			}
			name(wrote.RunID)
			tally.Written += wrote.Written
			tally.Recorded += wrote.Recorded
			for k, n := range wrote.Refused {
				tally.Refused[k] += n
			}
		}
		if fresh == 0 || !got.More {
			break
		}
	}
	marked := ""
	if asked.stopped == "" {
		var wrote struct {
			RunID   string `json:"run_id"`
			Written int    `json:"written"`
			Waiting int    `json:"waiting"`
			Text    string `json:"text"`
		}
		args := map[string]any{"judge": identity, "run_id": tally.RunID, "limit": limit, "project": flags["--project"]}
		if _, fault := link.call(ctx, "ruminate_marks", args, &wrote); fault != nil {
			return rumEnd(e, fault)
		}
		name(wrote.RunID)
		tally.Related, tally.Waiting, marked = wrote.Written, wrote.Waiting, wrote.Text
	}
	if asked.stopped != "" {
		tally.Stopped = asked.stopped
	}
	if asJSON {
		enc, _ := json.Marshal(tally)
		fmt.Fprintln(e.out, string(enc))
	} else {
		refused, parts := 0, []string{}
		for k, n := range tally.Refused {
			refused += n
			parts = append(parts, fmt.Sprintf("%s %d", k, n))
		}
		sort.Strings(parts)
		why := ""
		if refused > 0 {
			why = " (" + strings.Join(parts, ", ") + ")"
		}
		if mode != "none" {
			fmt.Fprintf(e.out, "asked %d: yes %d, no %d, unclear %d, failed %d\n", tally.Asked, tally.Yes, tally.No, tally.Unclear, tally.Failed)
			if len(tally.Models) > 0 {
				fmt.Fprintf(e.out, "answered by %s\n", strings.Join(tally.Models, ", "))
			}
			fmt.Fprintf(e.out, "fixes links written %d; answers remembered %d; answers the server refused %d%s\n", tally.Written, tally.Recorded, refused, why)
		}
		if marked != "" {
			fmt.Fprintln(e.out, marked)
		}
	}
	asked.explain()
	return asked.code()
}

func rumReport(ctx context.Context, e rumIO, flags map[string]string) int {
	mode := flags["--judge"]
	if mode == "" {
		mode = "none"
	}
	limit, ok1 := rumCount(flags, "--limit", 1<<30)
	days, ok2 := rumCount(flags, "--days", 1<<30)
	if !ok1 || !ok2 || !judgeModes[mode] {
		fmt.Fprintln(e.err, rumUsageText)
		return rumUsage
	}
	j, identity, ok := rumJudge(e, mode)
	if !ok {
		return rumJudgeConf
	}
	link, fault := rumLink(e)
	if fault != nil {
		return rumEnd(e, fault)
	}
	asked := newAsker(j, e)
	type answer struct {
		A          string `json:"a"`
		B          string `json:"b"`
		ARev       string `json:"a_rev"`
		BRev       string `json:"b_rev"`
		Verdict    string `json:"verdict"`
		AnsweredBy string `json:"answered_by,omitempty"`
	}
	answers, seen, final, rev := []answer{}, map[string]bool{}, false, ""
	for {
		var got struct {
			QuestionRev string `json:"question_rev"`
			System      string `json:"system"`
			Text        string `json:"text"`
			Questions   []struct {
				A    string `json:"a"`
				B    string `json:"b"`
				User string `json:"user"`
				ARev string `json:"a_rev"`
				BRev string `json:"b_rev"`
			} `json:"questions"`
		}
		args := map[string]any{"judge": identity, "project": flags["--project"], "limit": limit, "days": days,
			"as_of": flags["--as-of"], "answers": answers, "question_rev": rev, "final": final}
		raw, fault := link.call(ctx, "ruminate_report", args, &got)
		if fault != nil {
			return rumEnd(e, fault)
		}
		rev = got.QuestionRev
		fresh := 0
		for _, q := range got.Questions {
			key := strings.Join([]string{q.A, q.B, q.ARev, q.BRev}, "\x00")
			if final || seen[key] || j == nil {
				continue
			}
			seen[key] = true
			fresh++
			said := asked.ask(ctx, got.System, q.User)
			if said == "" {
				asked.explain()
				return asked.code()
			}
			answers = append(answers, answer{q.A, q.B, q.ARev, q.BRev, said, asked.model})
			if asked.stopped != "" {
				break
			}
		}
		if fresh == 0 {
			if _, asJSON := flags["--json"]; asJSON {
				fmt.Fprintln(e.out, string(raw))
			} else {
				fmt.Fprintln(e.out, got.Text)
			}
			asked.explain()
			return asked.code()
		}
		final = asked.stopped != ""
	}
}

// rumPrint makes one call and prints the text the server wrote for it.
func rumPrint(ctx context.Context, e rumIO, flags map[string]string, name string, args map[string]any) int {
	link, fault := rumLink(e)
	if fault != nil {
		return rumEnd(e, fault)
	}
	var got struct {
		Text string `json:"text"`
	}
	raw, fault := link.call(ctx, name, args, &got)
	if fault != nil {
		return rumEnd(e, fault)
	}
	if _, asJSON := flags["--json"]; asJSON {
		fmt.Fprintln(e.out, string(raw))
	} else {
		fmt.Fprintln(e.out, got.Text)
	}
	return rumDone
}

var rumTakes = map[string]map[string]bool{
	"run": {"--judge": true, "--limit": true, "--project": true, "--run": true, "--batch": true, "--json": false,
		"--questions": true, "--max-minutes": true, "--unattended": false},
	"schedule": {"--print": false, "--install": false, "--remove": false, "--every": true, "--judge": true, "--questions": true,
		"--max-minutes": true, "--project": true, "--os": true},
	"report": {"--judge": true, "--limit": true, "--project": true, "--days": true, "--as-of": true, "--json": false},
	"survey": {"--project": true, "--json": false},
	"links":  {"--settle": false, "--json": false},
	"recall": {"--pairs": true, "--json": false},
	"undo":   {"--run": true, "--json": false},
}

func ruminate(ctx context.Context, e rumIO, args []string) int {
	if len(args) == 0 || rumTakes[args[0]] == nil {
		fmt.Fprintln(e.err, rumUsageText)
		return rumUsage
	}
	flags, ok := rumFlags(args[1:], rumTakes[args[0]])
	if !ok {
		fmt.Fprintln(e.err, rumUsageText)
		return rumUsage
	}
	switch args[0] {
	case "run":
		return rumRun(ctx, e, flags)
	case "report":
		return rumReport(ctx, e, flags)
	case "schedule":
		return rumScheduleCmd(e, flags)
	case "survey":
		return rumPrint(ctx, e, flags, "ruminate_survey", map[string]any{"project": flags["--project"]})
	case "links":
		_, settle := flags["--settle"]
		return rumPrint(ctx, e, flags, "ruminate_links", map[string]any{"settle": settle})
	case "recall":
		pairs, ok := rumCount(flags, "--pairs", 1<<20)
		if !ok {
			fmt.Fprintln(e.err, rumUsageText)
			return rumUsage
		}
		args := map[string]any{}
		if pairs > 0 {
			args["pairs"] = pairs
		}
		return rumPrint(ctx, e, flags, "ruminate_recall", args)
	}
	if flags["--run"] == "" {
		fmt.Fprintln(e.err, rumUsageText)
		return rumUsage
	}
	return rumPrint(ctx, e, flags, "ruminate_undo", map[string]any{"run_id": flags["--run"]})
}

func runRuminate(args []string) int {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		// A second signal ends the program at once.
		<-ctx.Done()
		stop()
	}()
	return ruminate(ctx, rumIO{os.Stdout, os.Stderr}, args)
}
