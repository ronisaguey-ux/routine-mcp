package main

// Running a routine: fixed argv from the whitelist, ROUTINE_PARAM_* env plus JSON
// on stdin, per-routine timeout, head+tail output compression, and a background
// job whenever the declared timeout is over 120 s so a turn is never blocked.

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const (
	defaultTimeoutMS  = 120_000
	hardMaxTimeoutMS  = 900_000
	foregroundMaxMS   = 120_000
	headBytes         = 8 * 1024
	tailBytes         = 8 * 1024
	timeoutExitCode   = 124
)

type runResult struct {
	Group      string `json:"group"`
	Name       string `json:"name"`
	ExitCode   int    `json:"exit_code"`
	DurationMS int    `json:"duration_ms"`
	TimedOut   bool   `json:"timed_out"`
	Stdout     string `json:"stdout"`
	Stderr     string `json:"stderr"`
	StdoutBlob string `json:"stdout_blob,omitempty"`
}

func paramEnv(group, name string, args map[string]any) []string {
	env := os.Environ()
	for k, v := range args {
		key := "ROUTINE_PARAM_" + strings.ToUpper(envClean.ReplaceAllString(k, "_"))
		var s string
		if str, ok := v.(string); ok {
			s = str
		} else if b, err := json.Marshal(v); err == nil {
			s = string(b)
		}
		env = append(env, key+"="+s)
	}
	return append(env, "ROUTINE_GROUP="+group, "ROUTINE_NAME="+name)
}

func compressOut(text, group, name string) (string, string) {
	if len(text) <= headBytes+tailBytes {
		return text, ""
	}
	dir := sub("blobs")
	os.MkdirAll(dir, 0o755)
	blob := filepath.Join(dir, time.Now().UTC().Format("20060102T150405")+"-"+group+"__"+name+".log")
	if err := os.WriteFile(blob, []byte(text), 0o644); err != nil {
		return text[:headBytes+tailBytes], ""
	}
	omitted := len(text) - headBytes - tailBytes
	combined := text[:headBytes] + fmt.Sprintf("\n\n... [%d bytes omitted — full output at %s] ...\n\n", omitted, blob) + text[len(text)-tailBytes:]
	return combined, blob
}

func prepare(man manifest, args map[string]any, allowDraft bool) (argv []string, env []string, stdin string, err error) {
	validated, verr := validateArgs(args, man.Params)
	if verr != nil {
		return nil, nil, "", verr
	}
	if man.Status == statusDraft && !allowDraft {
		return nil, nil, "", fail("%s/%s is a draft: its verification run failed, so it is refused until you fix it", man.Group, man.Name)
	}
	if isDeleted(man.Group) {
		return nil, nil, "", fail("title deleted: group %q was deleted and no longer runs", man.Group)
	}
	base, err := runtimeArgv(man.Runtime)
	if err != nil {
		return nil, nil, "", err
	}
	typed, ok := validated.(map[string]any)
	if !ok {
		typed = map[string]any{}
	}
	payload, err := json.Marshal(typed)
	if err != nil {
		return nil, nil, "", err
	}
	script := filepath.Join(groupPath(man.Group), man.Entrypoint)
	return append(base, script), paramEnv(man.Group, man.Name, typed), string(payload), nil
}

func clampTimeout(ms int) int {
	if ms <= 0 {
		ms = defaultTimeoutMS
	}
	if ms > hardMaxTimeoutMS {
		ms = hardMaxTimeoutMS
	}
	return ms
}

func record(group, name string, code int, ms int, timedOut bool, stderr string) {
	appendJSONL(sub("ledger.jsonl"), map[string]any{
		"ts": nowISO(), "group": group, "name": name, "exit_code": code,
		"duration_ms": ms, "timed_out": timedOut, "stderr_bytes": len(stderr),
	})
}

// runForeground executes and waits. It never retries a failed side-effectful script.
func runForeground(man manifest, args map[string]any, allowDraft bool) (runResult, error) {
	argv, env, stdin, err := prepare(man, args, allowDraft)
	if err != nil {
		return runResult{}, err
	}
	timeout := time.Duration(clampTimeout(man.TimeoutMS)) * time.Millisecond
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Dir = groupPath(man.Group)
	cmd.Env = env
	cmd.Stdin = strings.NewReader(stdin)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	started := time.Now()
	if err := cmd.Start(); err != nil {
		return runResult{}, fail("cannot start %s: %v", man.Runtime, err)
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	timedOut := false
	select {
	case <-done:
	case <-time.After(timeout):
		timedOut = true
		if cmd.Process != nil {
			syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		}
		<-done
	}
	code := cmd.ProcessState.ExitCode()
	if timedOut {
		code = timeoutExitCode
		if errBuf.Len() == 0 {
			errBuf.WriteString(fmt.Sprintf("killed after %d ms", timeout.Milliseconds()))
		}
	}
	stdout, blob := compressOut(outBuf.String(), man.Group, man.Name)
	// stderr is never truncated on failure: it is the only place the reason lives.
	res := runResult{
		Group: man.Group, Name: man.Name, ExitCode: code,
		DurationMS: int(time.Since(started).Milliseconds()), TimedOut: timedOut,
		Stdout: stdout, Stderr: errBuf.String(), StdoutBlob: blob,
	}
	record(man.Group, man.Name, code, res.DurationMS, timedOut, res.Stderr)
	return res, nil
}

func wantsBackground(man manifest) bool {
	ms := man.TimeoutMS
	if ms == 0 {
		ms = defaultTimeoutMS
	}
	return ms > foregroundMaxMS
}

// startBackground returns a handle immediately and finishes the run in a goroutine,
// writing its state next to the job id.
func startBackground(man manifest, args map[string]any) (map[string]any, error) {
	argv, env, stdin, err := prepare(man, args, false)
	if err != nil {
		return nil, err
	}
	jobID := "job_" + randomHex(12)
	os.MkdirAll(sub("jobs"), 0o755)
	statePath := filepath.Join(sub("jobs"), jobID+".json")
	timeout := clampTimeout(man.TimeoutMS)
	state := map[string]any{
		"job_id": jobID, "group": man.Group, "name": man.Name,
		"status": "running", "started_at": nowISO(), "timeout_ms": timeout, "argv": argv,
	}
	if err := writeJSON(statePath, state); err != nil {
		return nil, err
	}
	go func() {
		started := time.Now()
		cmd := exec.Command(argv[0], argv[1:]...)
		cmd.Dir = groupPath(man.Group)
		cmd.Env = env
		cmd.Stdin = strings.NewReader(stdin)
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
		var outBuf, errBuf bytes.Buffer
		cmd.Stdout = &outBuf
		cmd.Stderr = &errBuf
		timedOut := false
		code := 1
		if err := cmd.Start(); err != nil {
			errBuf.WriteString(err.Error())
		} else {
			done := make(chan error, 1)
			go func() { done <- cmd.Wait() }()
			select {
			case <-done:
				code = cmd.ProcessState.ExitCode()
			case <-time.After(time.Duration(timeout) * time.Millisecond):
				timedOut = true
				if cmd.Process != nil {
					syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
				}
				<-done
				code = timeoutExitCode
			}
		}
		stdout, blob := compressOut(outBuf.String(), man.Group, man.Name)
		res := runResult{
			Group: man.Group, Name: man.Name, ExitCode: code,
			DurationMS: int(time.Since(started).Milliseconds()), TimedOut: timedOut,
			Stdout: stdout, Stderr: errBuf.String(), StdoutBlob: blob,
		}
		record(man.Group, man.Name, code, res.DurationMS, timedOut, res.Stderr)
		final := map[string]any{
			"job_id": jobID, "group": man.Group, "name": man.Name,
			"started_at": state["started_at"], "timeout_ms": timeout,
			"status": map[bool]string{true: "done", false: "failed"}[code == 0],
			"result": res,
		}
		writeJSON(statePath, final)
	}()
	return map[string]any{
		"job_id": jobID, "status": "running", "timeout_ms": timeout,
		"poll_with": "routine_job", "state_file": statePath,
	}, nil
}

func jobState(jobID string) (map[string]any, error) {
	if !strings.HasPrefix(jobID, "job_") {
		return nil, fail("job_id must look like job_<12 hex>")
	}
	state := map[string]any{}
	ok, err := readJSON(filepath.Join(sub("jobs"), jobID+".json"), &state)
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, fail("no such job: %s", jobID)
	}
	return state, nil
}

func randomHex(n int) string {
	const hexdigits = "0123456789abcdef"
	b := make([]byte, n)
	seed := time.Now().UnixNano()
	for i := range b {
		seed = seed*6364136223846793005 + 1442695040888963407
		b[i] = hexdigits[byte(seed>>33)%16]
	}
	return string(b)
}
