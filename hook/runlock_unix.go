//go:build !windows

package main

import (
	"errors"
	"os"
	"syscall"
)

// readPrivate is the bytes of a regular file this user owns and nobody else can read; a pipe or device is never opened to wait on.
func readPrivate(path string, max int64) ([]byte, error) {
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, errors.New("cannot be read")
	}
	f := os.NewFile(uintptr(fd), path)
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, errors.New("cannot be read")
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	switch {
	case !info.Mode().IsRegular():
		return nil, errors.New("is not a regular file")
	case !ok || int(st.Uid) != os.Getuid():
		return nil, errors.New("is not owned by this user")
	case info.Mode().Perm()&0o077 != 0:
		return nil, errors.New("can be read by other users: chmod 600 it")
	case info.Size() > max:
		return nil, errors.New("is too large to be a key")
	}
	raw := make([]byte, info.Size())
	n, err := f.ReadAt(raw, 0)
	if err != nil && n != len(raw) {
		return nil, errors.New("cannot be read")
	}
	return raw[:n], nil
}

// takeRunLock holds an OS lock on a file for as long as the process lives: the kernel gives it back when the holder dies.
// The file is never followed through a link and never removed.
func takeRunLock(path string) (func(), error) {
	fd, err := syscall.Open(path, syscall.O_RDWR|syscall.O_CREAT|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0o600)
	if err != nil {
		return nil, err
	}
	var st syscall.Stat_t
	if err := syscall.Fstat(fd, &st); err != nil || st.Mode&syscall.S_IFMT != syscall.S_IFREG {
		syscall.Close(fd)
		return nil, errors.New("the lock is not a regular file")
	}
	if err := syscall.Flock(fd, syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		syscall.Close(fd)
		if err == syscall.EWOULDBLOCK || err == syscall.EAGAIN {
			return nil, errLockHeld
		}
		return nil, err
	}
	return func() { syscall.Close(fd) }, nil
}
