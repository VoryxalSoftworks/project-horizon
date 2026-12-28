//go:build windows

package source

import (
	"encoding/base64"
	"errors"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Protect encrypts a password with a key of this machine (DPAPI), so that a copied file is of no use elsewhere. Not with a
// key of the account: an administrator adds the source, and the service reads it.
func Protect(password string) (string, error) {
	if password == "" {
		return "", nil
	}
	sealed, err := dpapi(password, func(in, out *windows.DataBlob) error {
		return windows.CryptProtectData(in, nil, nil, 0, nil, windows.CRYPTPROTECT_LOCAL_MACHINE|windows.CRYPTPROTECT_UI_FORBIDDEN, out)
	})
	return base64.StdEncoding.EncodeToString([]byte(sealed)), err
}

func unprotect(stored string) (string, error) {
	if stored == "" {
		return "", nil
	}
	sealed, err := base64.StdEncoding.DecodeString(stored)
	if err != nil || len(sealed) == 0 {
		return "", errors.New("the stored password is not readable: add the source again")
	}
	return dpapi(string(sealed), func(in, out *windows.DataBlob) error {
		return windows.CryptUnprotectData(in, nil, nil, 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, out)
	})
}

func dpapi(text string, step func(in, out *windows.DataBlob) error) (string, error) {
	data := []byte(text)
	in := windows.DataBlob{Size: uint32(len(data)), Data: &data[0]} // #nosec G115 -- a password
	var out windows.DataBlob
	if err := step(&in, &out); err != nil {
		return "", errors.New("the password could not be encrypted or decrypted: add the source again on this machine")
	}
	defer func() { _, _ = windows.LocalFree(windows.Handle(unsafe.Pointer(out.Data))) }() // #nosec G103 -- DPAPI allocates it
	return string(unsafe.Slice(out.Data, out.Size)), nil                                  // #nosec G103 -- copied before it is freed
}
