//go:build windows

package main

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"unsafe"
)

var (
	kernel32       = syscall.NewLazyDLL("kernel32.dll")
	procLockFileEx = kernel32.NewProc("LockFileEx")
)

const (
	lockExclusive      = 0x2
	lockFailAtOnce     = 0x1
	errLockViolation   = syscall.Errno(33)
	errSharingViolated = syscall.Errno(32)
	attrReparsePoint   = 0x400
)

// readPrivate is the bytes of a regular file nobody but this user can read.
func readPrivate(path string, max int64) ([]byte, error) {
	// The access list read is the one of the file a link leads to, not of the link.
	path, err := filepath.EvalSymlinks(path)
	if err != nil {
		return nil, errors.New("cannot be read")
	}
	info, err := os.Stat(path)
	if err != nil {
		return nil, errors.New("cannot be read")
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("is not a regular file")
	}
	if info.Size() > max {
		return nil, errors.New("is too large to be a key")
	}
	if open, err := othersCanRead(path); err != nil {
		return nil, errors.New("cannot be checked for who may read it")
	} else if open {
		return nil, errors.New("can be read by other users: run icacls on it with /inheritance:r /grant:r %USERNAME%:F")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, errors.New("cannot be read")
	}
	defer f.Close()
	raw := make([]byte, max+1)
	n, _ := f.Read(raw)
	if int64(n) > max {
		return nil, errors.New("is too large to be a key")
	}
	return raw[:n], nil
}

// takeRunLock holds LockFileEx on a handle for as long as the process lives: Windows gives it back when the holder dies.
// The file is never followed through a link and never removed.
func takeRunLock(path string) (func(), error) {
	name, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	h, err := syscall.CreateFile(name, syscall.GENERIC_READ|syscall.GENERIC_WRITE,
		syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE|syscall.FILE_SHARE_DELETE, nil, syscall.OPEN_ALWAYS,
		syscall.FILE_ATTRIBUTE_NORMAL|syscall.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if err != nil {
		return nil, err
	}
	var info syscall.ByHandleFileInformation
	if err := syscall.GetFileInformationByHandle(h, &info); err != nil || info.FileAttributes&(attrReparsePoint|syscall.FILE_ATTRIBUTE_DIRECTORY) != 0 {
		syscall.CloseHandle(h)
		return nil, errors.New("the lock is not a regular file")
	}
	var over syscall.Overlapped
	ok, _, errno := procLockFileEx.Call(uintptr(h), lockExclusive|lockFailAtOnce, 0, 1, 0, uintptr(unsafe.Pointer(&over)))
	if ok == 0 {
		syscall.CloseHandle(h)
		if errno == errLockViolation || errno == errSharingViolated || errno == syscall.ERROR_IO_PENDING {
			return nil, errLockHeld
		}
		return nil, errno
	}
	return func() { syscall.CloseHandle(h) }, nil
}
