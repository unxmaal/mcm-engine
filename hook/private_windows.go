//go:build windows

package main

import (
	"errors"
	"syscall"
	"unsafe"
)

var (
	advapi32        = syscall.NewLazyDLL("advapi32.dll")
	procDescribed   = advapi32.NewProc("ConvertStringSecurityDescriptorToSecurityDescriptorW")
	procListOf      = advapi32.NewProc("GetSecurityDescriptorDacl")
	procSetSecurity = advapi32.NewProc("SetNamedSecurityInfoW")
	procGetSecurity = advapi32.NewProc("GetNamedSecurityInfoW")
	procGetAce      = advapi32.NewProc("GetAce")
	procEqualSid    = advapi32.NewProc("EqualSid")
)

const (
	fileObject    = 1
	accessList    = 0x4
	noInheritance = 0x80000000
	allowEntry    = 0
	denyEntry     = 1
)

type accessHeader struct {
	Revision, Pad1 byte
	Size, Count    uint16
	Pad2           uint16
}

type accessEntry struct {
	Kind, Flags byte
	Size        uint16
	Mask        uint32
	Sid         uint32
}

func thisUser() (*syscall.Tokenuser, error) {
	token, err := syscall.OpenCurrentProcessToken()
	if err != nil {
		return nil, err
	}
	defer token.Close()
	return token.GetTokenUser()
}

// othersCanRead walks the access list: any allow entry for a SID that is not this user's counts.
func othersCanRead(path string) (bool, error) {
	user, err := thisUser()
	if err != nil {
		return false, err
	}
	name, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return false, err
	}
	var list *accessHeader
	var descriptor *byte
	if code, _, _ := procGetSecurity.Call(uintptr(unsafe.Pointer(name)), fileObject, accessList, 0, 0,
		uintptr(unsafe.Pointer(&list)), 0, uintptr(unsafe.Pointer(&descriptor))); code != 0 {
		return false, syscall.Errno(code)
	}
	defer syscall.LocalFree(syscall.Handle(uintptr(unsafe.Pointer(descriptor))))
	if list == nil {
		return true, nil
	}
	for i := 0; i < int(list.Count); i++ {
		var entry *accessEntry
		if ok, _, e := procGetAce.Call(uintptr(unsafe.Pointer(list)), uintptr(i), uintptr(unsafe.Pointer(&entry))); ok == 0 {
			return false, e
		}
		if entry.Kind == denyEntry {
			continue
		}
		if entry.Kind != allowEntry {
			return true, nil
		}
		if same, _, _ := procEqualSid.Call(uintptr(unsafe.Pointer(&entry.Sid)), uintptr(unsafe.Pointer(user.User.Sid))); same == 0 {
			return true, nil
		}
	}
	return false, nil
}

// makePrivate replaces the access list with one entry, full control for this user, and stops inheritance.
func makePrivate(path string, dir bool) error {
	user, err := thisUser()
	if err != nil {
		return err
	}
	sid, err := user.User.Sid.String()
	if err != nil {
		return err
	}
	flags := ""
	if dir {
		flags = "OICI"
	}
	text, err := syscall.UTF16PtrFromString("D:P(A;" + flags + ";FA;;;" + sid + ")")
	if err != nil {
		return err
	}
	var descriptor *byte
	if ok, _, e := procDescribed.Call(uintptr(unsafe.Pointer(text)), 1, uintptr(unsafe.Pointer(&descriptor)), 0); ok == 0 {
		return e
	}
	defer syscall.LocalFree(syscall.Handle(uintptr(unsafe.Pointer(descriptor))))
	var list *accessHeader
	var present, defaulted int32
	if ok, _, e := procListOf.Call(uintptr(unsafe.Pointer(descriptor)), uintptr(unsafe.Pointer(&present)),
		uintptr(unsafe.Pointer(&list)), uintptr(unsafe.Pointer(&defaulted))); ok == 0 {
		return e
	}
	if present == 0 || list == nil {
		return errors.New("no access list could be made")
	}
	name, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return err
	}
	if code, _, _ := procSetSecurity.Call(uintptr(unsafe.Pointer(name)), fileObject, accessList|noInheritance, 0, 0,
		uintptr(unsafe.Pointer(list)), 0); code != 0 {
		return syscall.Errno(code)
	}
	return nil
}
