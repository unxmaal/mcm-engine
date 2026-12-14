//go:build windows

package main

import (
	"os"
	"time"
)

// lockFile holds an exclusively created file for the write. A holder that died is
// ignored after a second, and any failure returns unlocked.
func lockFile(path string) func() {
	held := path + ".held"
	deadline := time.Now().Add(time.Second)
	for {
		f, err := os.OpenFile(held, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
		if err == nil {
			f.Close()
			return func() { os.Remove(held) }
		}
		if time.Now().After(deadline) {
			os.Remove(held)
			return func() {}
		}
		time.Sleep(5 * time.Millisecond)
	}
}
