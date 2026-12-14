//go:build !windows

package main

import (
	"os"
	"syscall"
)

// lockFile takes the same flock the Python hook takes. It returns unlocked on any failure.
func lockFile(path string) func() {
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return func() {}
	}
	syscall.Flock(int(f.Fd()), syscall.LOCK_EX)
	return func() { f.Close() }
}
