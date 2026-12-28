//go:build !windows

package source

// Protect leaves the password as it is: sources.json is of mode 0600, and a key beside it would protect nothing. Use
// password_file for a secret that another program keeps, such as a systemd credential.
func Protect(password string) (string, error) { return password, nil }

func unprotect(stored string) (string, error) { return stored, nil }
