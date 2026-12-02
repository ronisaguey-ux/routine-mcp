// Package main — routine-mcp, Go runtime (standard library only).
//
// Paths, slugs, descriptions, atomic JSON, and the registry that holds the
// frozen title snapshot. The invariant: only group TITLES are frozen into
// tools/list; descriptions and per-routine schemas are read live.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const (
	statusActive  = "active"
	statusDraft   = "draft"
	statusDeleted = "deleted"
	titlePrefix   = "grp__"
	maxDescWords  = 100
	minDescWords  = 10
)

var (
	slugRe   = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,62}$`)
	wordSep  = regexp.MustCompile(`\s+`)
	envClean = regexp.MustCompile(`[^A-Za-z0-9]`)
)

// routineErr is a refusal the caller can act on; it becomes a tool error, never a crash.
type routineErr struct{ msg string }

func (e routineErr) Error() string { return e.msg }

func fail(format string, args ...any) error { return routineErr{fmt.Sprintf(format, args...)} }

func rootDir() string {
	if v := os.Getenv("ROUTINE_MCP_DIR"); v != "" {
		return v
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "routine-mcp")
}

func sub(name string) string { return filepath.Join(rootDir(), name) }

func ensureDirs() error {
	for _, d := range []string{rootDir(), sub("groups"), sub("history"), sub("blobs"), sub("jobs")} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			return err
		}
	}
	return nil
}

func nowISO() string { return time.Now().UTC().Format("2006-01-02T15:04:05Z") }

func readJSON(path string, out any) (bool, error) {
	b, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if len(strings.TrimSpace(string(b))) == 0 {
		return false, nil
	}
	if err := json.Unmarshal(b, out); err != nil {
		return false, fail("%s is not valid JSON: %v", filepath.Base(path), err)
	}
	return true, nil
}

// writeJSON is atomic: a crash mid-write must never leave half a registry.
func writeJSON(path string, v any) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	b = append(b, '\n')
	tmp, err := os.CreateTemp(filepath.Dir(path), ".tmp-")
	if err != nil {
		return err
	}
	name := tmp.Name()
	if _, err := tmp.Write(b); err != nil {
		tmp.Close()
		os.Remove(name)
		return err
	}
	if err := tmp.Close(); err != nil {
		os.Remove(name)
		return err
	}
	return os.Rename(name, path)
}

func appendJSONL(path string, v any) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = f.Write(append(b, '\n'))
	return err
}

func checkSlug(v, what string) (string, error) {
	if !slugRe.MatchString(v) {
		return "", fail("%s must match [a-z0-9][a-z0-9_-]{0,62} (lowercase, digits, dash, underscore): got %q", what, v)
	}
	return v, nil
}

func checkDesc(s string) (string, error) {
	words := 0
	for _, w := range wordSep.Split(strings.TrimSpace(s), -1) {
		if w != "" {
			words++
		}
	}
	if words > maxDescWords {
		return "", fail("description is %d words; the cap is %d. Say what it does and when to use it, nothing else.", words, maxDescWords)
	}
	return strings.TrimSpace(s), nil
}

func descWarning(s string) string {
	words := 0
	for _, w := range wordSep.Split(strings.TrimSpace(s), -1) {
		if w != "" {
			words++
		}
	}
	if words < minDescWords {
		return fmt.Sprintf("description is only %d words; an agent picking a tool needs ~20-100", words)
	}
	return ""
}

func checkRelPath(p string) (string, error) {
	if strings.TrimSpace(p) == "" {
		return "", fail("file path must be a non-empty string")
	}
	if filepath.IsAbs(p) || strings.Contains(p, "..") {
		return "", fail("file path must be relative and inside the group directory: %q", p)
	}
	return p, nil
}

// interpreters is the whole whitelist: a manifest names one of these three and
// nothing else, so a routine cannot smuggle another shell or binary onto the box.
var interpreters = map[string][]string{
	"bash":    {"/bin/bash", "-e", "-o", "pipefail"},
	"python":  {"python3"},
	"python3": {"python3"},
	"node":    {"node"},
}

func runtimeArgv(name string) ([]string, error) {
	a, ok := interpreters[name]
	if !ok {
		return nil, fail("runtime must be one of bash, node, python, python3: got %q", name)
	}
	out := make([]string, len(a))
	copy(out, a)
	return out, nil
}
