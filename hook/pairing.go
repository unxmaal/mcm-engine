package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// mcm-hook pair, status, unpair: this machine's own key, enrolled once with a server and kept beside the settings.

const (
	pairPrefix  = "mcm-pair-v1."
	pairMax     = 4096
	pairTimeout = 30 * time.Second
	keyName     = "client.key"
	certName    = "client.crt"
	makeAnother = "Make a new one with `mcm-engine pair` on the server."
)

var (
	tokenForm     = regexp.MustCompile(`^[0-9a-f]{16}\.[A-Za-z0-9_-]{22,128}$`)
	clientForm    = regexp.MustCompile(`^[0-9a-f]{32}$`)
	errNotPairing = errors.New("that is not a pairing string this version reads. Nothing was sent. " + makeAnother)
	pairSteps     = []string{"enrolled", "written", "verified", "switched"}
	pairStep      = func(string) {}
)

type pairing struct {
	URL     string `json:"url"`
	Pin     string `json:"pin"`
	Token   string `json:"token"`
	Expires int64  `json:"expires"`
}

// parsePairing mirrors clients.parse_pairing and is stricter: one object, known members only, nothing after it.
func parsePairing(text string) (pairing, error) {
	var p pairing
	text = strings.TrimSpace(text)
	if len(text) > pairMax || !strings.HasPrefix(text, pairPrefix) {
		return p, errNotPairing
	}
	raw, err := base64.RawURLEncoding.Strict().DecodeString(strings.TrimRight(text[len(pairPrefix):], "="))
	if err != nil {
		return p, errNotPairing
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if dec.Decode(&p) != nil {
		return pairing{}, errNotPairing
	}
	if _, err := dec.Token(); err != io.EOF {
		return pairing{}, errNotPairing
	}
	u, err := url.Parse(p.URL)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.Path != "" || u.RawQuery != "" ||
		u.Fragment != "" || strings.HasSuffix(p.URL, "/") || strings.HasSuffix(p.URL, "?") || strings.HasSuffix(p.URL, "#") {
		return pairing{}, errNotPairing
	}
	if !pinForm.MatchString(p.Pin) || !tokenForm.MatchString(p.Token) || p.Expires <= 0 {
		return pairing{}, errNotPairing
	}
	return p, nil
}

type pairOpts struct {
	file    string
	replace bool
	ask     func(old serverConf) bool
}

func withoutName(text string) string { return strings.TrimPrefix(text, "mcm-hook: ") }

// enroll sends the token and a request signed by key to the pinned server; the pin is checked before either is written.
func enroll(p pairing, key *ecdsa.PrivateKey) (certPEM []byte, name string, status int, said string, err error) {
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{}, key)
	if err != nil {
		return nil, "", 0, "", errors.New("the certificate request could not be made")
	}
	body, _ := json.Marshal(map[string]string{"token": p.Token,
		"csr": string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE REQUEST", Bytes: der}))})
	up, err := newUpstream(serverConf{URL: p.URL, Pin: p.Pin}, pairTimeout)
	if err != nil {
		return nil, "", 0, "", errNotPairing
	}
	up.token = ""
	defer up.client.CloseIdleConnections()
	ctx, cancel := context.WithTimeout(context.Background(), pairTimeout)
	defer cancel()
	status, _, raw, err := up.doMax(ctx, http.MethodPost, "/api/v1/enroll", body, enrollMax)
	if err != nil {
		return nil, "", 0, "", errors.New(withoutName(up.why(err)))
	}
	var reply struct {
		Error  string `json:"error"`
		Client struct {
			Name string `json:"name"`
		} `json:"client"`
		Certificate string `json:"certificate"`
	}
	shaped := json.Unmarshal(raw, &reply) == nil
	if status == http.StatusOK && !shaped {
		return nil, "", status, "", errors.New("the server answered the pairing request with something this version does not read. Nothing was changed here")
	}
	if status != http.StatusOK {
		return nil, "", status, reply.Error, nil
	}
	block, _ := pem.Decode([]byte(reply.Certificate))
	if block == nil || block.Type != "CERTIFICATE" {
		return nil, "", status, "", errors.New("the server's reply holds no certificate. Nothing was changed")
	}
	leaf, err := x509.ParseCertificate(block.Bytes)
	if err != nil || !key.PublicKey.Equal(leaf.PublicKey) {
		return nil, "", status, "", errors.New("the server's reply holds a certificate for another key. Nothing was changed")
	}
	return pem.EncodeToMemory(block), reply.Client.Name, status, "", nil
}

func randomName() (string, error) {
	raw := make([]byte, 16)
	if _, err := rand.Read(raw); err != nil {
		return "", errors.New("no random source")
	}
	return hex.EncodeToString(raw), nil
}

func writeSynced(path string, raw []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	_, err = f.Write(raw)
	if serr := f.Sync(); err == nil {
		err = serr
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
}

func syncDir(dir string) {
	if d, err := os.Open(dir); err == nil {
		d.Sync()
		d.Close()
	}
}

// keepClient writes the key and certificate into a new directory only this user can open.
func keepClient(dir string, key *ecdsa.PrivateKey, certPEM []byte) error {
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(dir), 0o700); err != nil {
		return err
	}
	for _, above := range []string{filepath.Dir(filepath.Dir(dir)), filepath.Dir(dir)} {
		if err := keptPrivate(above, true); err != nil {
			return err
		}
	}
	if err := os.Mkdir(dir, 0o700); err != nil {
		return err
	}
	if err := makePrivate(dir, true); err != nil {
		return err
	}
	for name, raw := range map[string][]byte{keyName: pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), certName: certPEM} {
		path := filepath.Join(dir, name)
		if err := writeSynced(path, raw); err != nil {
			return err
		}
		if err := makePrivate(path, false); err != nil {
			return err
		}
	}
	syncDir(dir)
	syncDir(filepath.Dir(dir))
	return nil
}

// keptPrivate closes a path this user owns to everyone else, or says it could not.
func keptPrivate(path string, dir bool) error {
	open, err := othersCanRead(path)
	if err == nil && open {
		if err = makePrivate(path, dir); err == nil {
			open, err = othersCanRead(path)
		}
	}
	if err != nil {
		return fmt.Errorf("%s cannot be checked or made private to this user", path)
	}
	if open {
		return fmt.Errorf("%s can be read by other users and could not be made private", path)
	}
	return nil
}

// clientCert loads the pair a pairing kept. Every directory from the settings home down to the key is closed to others first, or the pair is not used.
func clientCert(dir string) (tls.Certificate, error) {
	again := "Pair again: `mcm-hook pair --replace`"
	key := filepath.Join(dir, keyName)
	for _, path := range []string{filepath.Dir(filepath.Dir(dir)), filepath.Dir(dir), dir, key} {
		if err := keptPrivate(path, path != key); err != nil {
			return tls.Certificate{}, fmt.Errorf("this machine's key is not used: %s. %s", err, again)
		}
	}
	pair, err := tls.LoadX509KeyPair(filepath.Join(dir, certName), key)
	if err != nil {
		return tls.Certificate{}, fmt.Errorf("this machine's key and certificate in %s do not load. %s", dir, again)
	}
	return pair, nil
}

// proves makes one call as the new client, read from disk the way every other command reads it.
func proves(conf serverConf) error {
	up, err := newUpstream(conf, pairTimeout)
	if err != nil {
		return err
	}
	defer up.client.CloseIdleConnections()
	ctx, cancel := context.WithTimeout(context.Background(), pairTimeout)
	defer cancel()
	status, _, raw, err := up.doMax(ctx, http.MethodGet, "/api/v1/capabilities", nil, listMax)
	if err != nil {
		return errors.New(withoutName(up.why(err)))
	}
	if status != http.StatusOK {
		return errors.New(withoutName(up.unexpected(status, raw)))
	}
	return nil
}

// removeClient removes a client directory only if its name is one pairing makes and it holds nothing but what pairing writes.
func removeClient(dir string) {
	entries, err := os.ReadDir(dir)
	if err != nil || !clientForm.MatchString(filepath.Base(dir)) {
		return
	}
	for _, e := range entries {
		if e.IsDir() || (e.Name() != keyName && e.Name() != certName) {
			return
		}
	}
	for _, e := range entries {
		os.Remove(filepath.Join(dir, e.Name()))
	}
	os.Remove(dir)
}

// sweep removes the client directories pairing made, but for the one in use, and the settings files a dead run left half made. Nothing else beside them is touched.
func sweep(file, keep string) {
	home := filepath.Dir(file)
	entries, _ := os.ReadDir(filepath.Join(home, "clients"))
	for _, e := range entries {
		if e.Name() != keep {
			removeClient(filepath.Join(home, "clients", e.Name()))
		}
	}
	os.Remove(filepath.Join(home, "clients"))
	half := filepath.Base(file) + ".new-"
	entries, _ = os.ReadDir(home)
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), half) && clientForm.MatchString(strings.TrimPrefix(e.Name(), half)) && !e.IsDir() {
			os.Remove(filepath.Join(home, e.Name()))
		}
	}
}

// doPair enrolls a new key and switches to it with one rename of the settings file; until that rename the old pairing is the one in use.
func doPair(text string, o pairOpts) (serverConf, error) {
	none := serverConf{}
	if strings.TrimSpace(text) == "" {
		return none, errors.New("no pairing string was given on input. Nothing was sent. " + makeAnother)
	}
	p, err := parsePairing(text)
	if err != nil {
		return none, err
	}
	if time.Now().Unix() >= p.Expires {
		return none, errors.New("this pairing string has run out. Nothing was sent. " + makeAnother)
	}
	file := o.file
	if file == "" {
		if file, err = defaultServerFile(); err != nil {
			return none, errors.New("there is no place to keep the pairing: this user's config directory is not known. Nothing was sent")
		}
	}
	home := filepath.Dir(file)
	if err := os.MkdirAll(home, 0o700); err != nil {
		return none, fmt.Errorf("%s cannot be made. Nothing was sent", home)
	}
	unlock, ok := tryLock(filepath.Join(home, "pair.lock"), 0)
	if !ok {
		return none, errors.New("another `mcm-hook pair` is running here. Nothing was sent or changed by this one")
	}
	defer unlock()
	if _, err := os.Stat(file); err == nil && !o.replace {
		old, _ := readServerFile(file)
		if o.ask == nil {
			return none, fmt.Errorf("this machine is already paired with %s. Nothing was sent. To replace that pairing run `mcm-hook pair --replace`; the old one is kept until the new one works", shown(old.URL))
		}
		if !o.ask(old) {
			return none, errors.New("the pairing was left as it is. Nothing was sent")
		}
	}
	id, err := randomName()
	if err != nil {
		return none, err
	}
	var key *ecdsa.PrivateKey
	var certPEM []byte
	var name string
	for try := 0; ; try++ {
		if key, err = ecdsa.GenerateKey(elliptic.P256(), rand.Reader); err != nil {
			return none, errors.New("no key could be made")
		}
		var status int
		var said string
		if certPEM, name, status, said, err = enroll(p, key); err != nil {
			if !strings.Contains(err.Error(), "Nothing was") {
				err = errors.New(strings.TrimSuffix(err.Error(), ".") + ". Nothing was changed here")
			}
			return none, err
		}
		if status == http.StatusOK {
			break
		}
		switch {
		case status == http.StatusConflict && try == 0:
			continue
		case status == http.StatusConflict:
			return none, errors.New("the server says it already knows this machine's key, twice, each time for a new key. Nothing was changed here")
		case status == http.StatusForbidden:
			return none, errors.New("the server refused this pairing string: it was already used, has run out, or is not one of its own. Nothing was changed here. " + makeAnother)
		}
		return none, fmt.Errorf("the server at %s answered the pairing request with HTTP %d %s. Nothing was changed here; the server may be older than this client", p.URL, status, shown(said))
	}
	pairStep("enrolled")
	dir := filepath.Join(home, "clients", id)
	conf := serverConf{URL: p.URL, Pin: p.Pin, Client: dir, Name: name}
	if err := keepClient(dir, key, certPEM); err != nil {
		removeClient(dir)
		return none, fmt.Errorf("the key could not be kept under %s (%s). The old pairing, if any, is unchanged", home, err)
	}
	pairStep("written")
	if err := proves(conf); err != nil {
		removeClient(dir)
		return none, fmt.Errorf("the server enrolled this machine but the first call over the new pairing failed, so the old pairing, if any, is kept: %s", err)
	}
	pairStep("verified")
	raw, _ := json.Marshal(map[string]string{"url": p.URL, "pin": p.Pin, "client": id, "name": name})
	fresh := file + ".new-" + id
	err = writeSynced(fresh, append(raw, '\n'))
	if err == nil {
		err = os.Rename(fresh, file)
	}
	if err != nil {
		os.Remove(fresh)
		removeClient(dir)
		return none, fmt.Errorf("%s could not be written. The old pairing, if any, is unchanged", file)
	}
	syncDir(home)
	pairStep("switched")
	sweep(file, id)
	return conf, nil
}

// shown is text from a server or a file made safe to print on one line.
func shown(text string) string {
	if len(text) > 200 {
		text = text[:200]
	}
	return strings.Trim(strconv.QuoteToASCII(text), `"`)
}

func atTerminal(f *os.File) bool {
	info, err := f.Stat()
	return err == nil && info.Mode()&os.ModeCharDevice != 0
}

// commandArgs reads --replace and --file PATH; anything else is not an argument these commands take.
func commandArgs(args []string, replace bool) (file string, replaced bool, ok bool) {
	for i := 0; i < len(args); i++ {
		switch {
		case args[i] == "--replace" && replace:
			replaced = true
		case args[i] == "--file" && i+1 < len(args) && args[i+1] != "":
			file = args[i+1]
			i++
		default:
			return "", false, false
		}
	}
	return file, replaced, true
}

func runPair(args []string) int {
	file, replace, ok := commandArgs(args, true)
	if !ok {
		fmt.Fprintln(os.Stderr, "mcm-hook pair: the pairing string is read from input, never from an argument, where every program on this machine could read it. Run `mcm-hook pair` and paste it, or pipe it in; the arguments are --replace and --file PATH. Nothing was sent.")
		return 2
	}
	opts := pairOpts{file: file, replace: replace}
	var text string
	if atTerminal(os.Stdin) {
		rd := bufio.NewReader(os.Stdin)
		fmt.Fprint(os.Stderr, "Pairing string from `mcm-engine pair`: ")
		text, _ = rd.ReadString('\n')
		opts.ask = func(old serverConf) bool {
			fmt.Fprintf(os.Stderr, "This machine is already paired with %s. Replace that pairing? The old one is kept until the new one works. [y/N] ", shown(old.URL))
			answer, _ := rd.ReadString('\n')
			answer = strings.ToLower(strings.TrimSpace(answer))
			return answer == "y" || answer == "yes"
		}
	} else {
		raw, _ := io.ReadAll(io.LimitReader(os.Stdin, pairMax+1))
		text = string(raw)
	}
	conf, err := doPair(text, opts)
	if err != nil {
		fmt.Fprintln(os.Stderr, "mcm-hook pair: "+strings.TrimSuffix(err.Error(), ".")+".")
		return 1
	}
	if note := ignoredNote(conf); note != "" {
		fmt.Fprintln(os.Stderr, "mcm-hook pair: "+note)
	}
	fmt.Fprintf(os.Stdout, "mcm-hook: paired with %s as \"%s\". One call over the new link was answered.\n", conf.URL, shown(conf.Name))
	return 0
}

// runStatus says in plain words where the server is, whether its key is the pinned one, and whether this client is accepted.
func runStatus(args []string) int {
	file, _, ok := commandArgs(args, false)
	if !ok {
		fmt.Fprintln(os.Stderr, "mcm-hook status: the only argument is --file PATH.")
		return 2
	}
	conf, err := serverSettings()
	if file != "" {
		if conf, err = readServerFile(file); err == nil && conf.Client == "" {
			err = fmt.Errorf("%s holds no pairing", file)
		}
	}
	if err != nil {
		fmt.Fprintln(os.Stdout, "not set up: "+strings.TrimSuffix(err.Error(), ".")+". To pair this machine run `mcm-engine pair` on the server, then `mcm-hook pair` here.")
		return 1
	}
	fmt.Fprintln(os.Stdout, "server: "+shown(conf.URL))
	if note := ignoredNote(conf); note != "" {
		fmt.Fprintln(os.Stdout, "settings: "+note)
	}
	up, err := newUpstream(conf, pairTimeout)
	if err != nil {
		fmt.Fprintln(os.Stdout, "settings: "+err.Error())
		return 1
	}
	defer up.client.CloseIdleConnections()
	ctx, cancel := context.WithTimeout(context.Background(), pairTimeout)
	defer cancel()
	status, _, raw, err := up.doMax(ctx, http.MethodGet, "/api/v1/capabilities", nil, listMax)
	if err != nil {
		fmt.Fprintln(os.Stdout, "link: "+withoutName(up.why(err)))
		return 1
	}
	if conf.Pin != "" {
		fmt.Fprintln(os.Stdout, "server key: matches the pin")
	}
	if status != http.StatusOK {
		fmt.Fprintln(os.Stdout, "this client: "+withoutName(up.unexpected(status, raw)))
		return 1
	}
	switch {
	case conf.Client != "":
		fmt.Fprintf(os.Stdout, "this client: paired as \"%s\" and accepted by the server\n", shown(conf.Name))
	default:
		fmt.Fprintln(os.Stdout, "this client: not paired; the server answers without a client key ("+up.how+")")
	}
	return 0
}

// runUnpair removes a pairing this program wrote, and only that: a file it cannot read as one is left alone.
func runUnpair(args []string) int {
	file, _, ok := commandArgs(args, false)
	if !ok {
		fmt.Fprintln(os.Stderr, "mcm-hook unpair: the only argument is --file PATH.")
		return 2
	}
	if file == "" {
		var err error
		if file, err = defaultServerFile(); err != nil {
			fmt.Fprintln(os.Stderr, "mcm-hook unpair: this user's config directory is not known; nothing was removed.")
			return 1
		}
	}
	if _, err := os.Stat(file); err != nil {
		fmt.Fprintln(os.Stderr, "mcm-hook unpair: this machine is not paired; nothing was removed.")
		return 1
	}
	conf, err := readServerFile(file)
	if err != nil || conf.Client == "" {
		fmt.Fprintf(os.Stderr, "mcm-hook unpair: %s is not a pairing `mcm-hook pair` wrote; nothing was removed.\n", file)
		return 1
	}
	unlock, ok := tryLock(filepath.Join(filepath.Dir(file), "pair.lock"), 0)
	if !ok {
		fmt.Fprintln(os.Stderr, "mcm-hook unpair: `mcm-hook pair` is running here; nothing was removed.")
		return 1
	}
	defer unlock()
	if err := os.Remove(file); err != nil {
		fmt.Fprintf(os.Stderr, "mcm-hook unpair: %s could not be removed; nothing was changed.\n", file)
		return 1
	}
	sweep(file, "")
	who := "NAME (see `mcm-engine clients list`)"
	if conf.Name != "" {
		who = "\"" + shown(conf.Name) + "\""
	}
	fmt.Fprintf(os.Stdout, "mcm-hook: unpaired; this machine's key, certificate and settings are removed. The server still lists this client: remove it there with `mcm-engine clients revoke %s`.\n", who)
	return 0
}
