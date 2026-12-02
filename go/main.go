package main

// Entry point and the JSON-RPC 2.0 wire. Everything a call DOES lives in
// tools.go; this file only frames the protocol, and announces the one legal
// list change — right after sync_compactor publishes a new snapshot.

import (
	"bufio"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const protocolVersion = "2025-06-18"

var (
	outMu sync.Mutex
)

func emit(v any) {
	b, err := json.Marshal(v)
	if err != nil {
		return
	}
	outMu.Lock()
	defer outMu.Unlock()
	os.Stdout.Write(append(b, '\n'))
}

func notifyListChanged() {
	emit(map[string]any{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
}

func handle(msg map[string]any) map[string]any {
	method, _ := msg["method"].(string)
	msgID, hasID := msg["id"]
	reply := func(result any, rpcErr map[string]any) map[string]any {
		if !hasID {
			return nil
		}
		out := map[string]any{"jsonrpc": "2.0", "id": msgID}
		if rpcErr != nil {
			out["error"] = rpcErr
		} else {
			out["result"] = result
		}
		return out
	}
	switch method {
	case "initialize":
		return reply(map[string]any{
			"protocolVersion": protocolVersion,
			"capabilities":    map[string]any{"tools": map[string]any{"listChanged": true}},
			"serverInfo":      map[string]any{"name": "routine-mcp", "version": "1.0.0"},
			"instructions": "Routine arsenal. Group titles are the only thing frozen into this list; " +
				"call a grp__<group> entry to see its routines, run_routine to execute one, " +
				"search_extra_titles for titles created since the last compaction.",
		}, nil)
	case "notifications/initialized", "initialized", "notifications/cancelled":
		return nil
	case "ping":
		return reply(map[string]any{}, nil)
	case "tools/list":
		return reply(map[string]any{"tools": toolList()}, nil)
	case "resources/list":
		return reply(map[string]any{"resources": []any{}}, nil)
	case "prompts/list":
		return reply(map[string]any{"prompts": []any{}}, nil)
	case "tools/call":
		params, _ := msg["params"].(map[string]any)
		name, _ := params["name"].(string)
		args, _ := params["arguments"].(map[string]any)
		if args == nil {
			args = map[string]any{}
		}
		value, err := callTool(name, args)
		if err != nil {
			return reply(map[string]any{
				"content": []map[string]any{{"type": "text", "text": "ERROR: " + err.Error()}},
				"isError": true,
			}, nil)
		}
		if name == "sync_compactor" {
			if m, ok := value.(map[string]any); ok {
				if changed, _ := m["changed"].(bool); changed {
					notifyListChanged()
				}
			}
		}
		text, merr := json.MarshalIndent(value, "", "  ")
		if merr != nil {
			text = []byte(fmt.Sprintf("%v", value))
		}
		return reply(map[string]any{"content": []map[string]any{{"type": "text", "text": string(text)}}}, nil)
	}
	return reply(nil, map[string]any{"code": -32601, "message": "method not found: " + method})
}

func serve() int {
	if err := ensureDirs(); err != nil {
		fmt.Fprintln(os.Stderr, "routine-mcp:", err)
		return 1
	}
	reader := bufio.NewReaderSize(os.Stdin, 1<<20)
	for {
		line, err := reader.ReadString('\n')
		if len(strings.TrimSpace(line)) > 0 {
			var msg map[string]any
			if jerr := json.Unmarshal([]byte(line), &msg); jerr != nil {
				emit(map[string]any{"jsonrpc": "2.0", "id": nil, "error": map[string]any{"code": -32700, "message": "parse error: " + jerr.Error()}})
			} else if out := handle(msg); out != nil {
				emit(out)
			}
		}
		if err != nil {
			if err == io.EOF {
				return 0
			}
			return 0
		}
	}
}

func cmdSync(force bool) int {
	out, err := syncNow(force)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	b, _ := json.MarshalIndent(out, "", "  ")
	fmt.Println(string(b))
	return 0
}

func cmdList() int {
	rows := []string{}
	groups := append(liveGroups(), deletedGroups()...)
	for _, g := range groups {
		for _, m := range listRoutines(g, true) {
			syncMark := "synced "
			if m.PendingSync {
				syncMark = "pending"
			}
			desc := m.Description
			if len(desc) > 70 {
				desc = desc[:70]
			}
			rows = append(rows, fmt.Sprintf("%s/%s v%d %s %s %s", g, m.Name, m.Version, m.Status, syncMark, desc))
		}
	}
	if len(rows) == 0 {
		fmt.Println("(empty arsenal)")
		return 0
	}
	fmt.Println(strings.Join(rows, "\n"))
	return 0
}

func cmdStats() int {
	v, err := statsReport()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	b, _ := json.MarshalIndent(v, "", "  ")
	fmt.Println(string(b))
	return 0
}

// cmdWatch syncs whenever the compaction window moves. Belt and braces: the
// sync.trigger file counts as a move too.
func cmdWatch() int {
	home, _ := os.UserHomeDir()
	window := os.Getenv("MEMCONDOM_STATE")
	if window == "" {
		window = filepath.Join(home, ".local", "state", "memory-condom")
	}
	windowFile := filepath.Join(window, "memory_window.json")
	fmt.Printf("watching %s and %s\n", windowFile, sub("sync.trigger"))
	var lastMod time.Time
	for {
		mod := time.Time{}
		if st, err := os.Stat(windowFile); err == nil {
			mod = st.ModTime()
		}
		triggered := false
		if _, err := os.Stat(sub("sync.trigger")); err == nil {
			triggered = true
		}
		if (!mod.IsZero() && mod.After(lastMod)) || triggered {
			lastMod = mod
			if out, err := syncNow(false); err == nil {
				if changed, _ := out["changed"].(bool); changed {
					fmt.Printf("synced: +%v -%v\n", out["added"], out["removed"])
				}
			}
		}
		time.Sleep(3 * time.Second)
	}
}

func sha256Hex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func copyTree(src, dst string) error {
	return filepath.Walk(src, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if info.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		b, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			return err
		}
		return os.WriteFile(target, b, info.Mode())
	})
}

func main() {
	cmd := ""
	if len(os.Args) > 1 {
		cmd = os.Args[1]
	}
	code := 0
	switch cmd {
	case "", "serve":
		code = serve()
	case "sync":
		force := false
		for _, a := range os.Args[2:] {
			if a == "--force" || a == "-f" {
				force = true
			}
		}
		code = cmdSync(force)
	case "list":
		code = cmdList()
	case "stats":
		code = cmdStats()
	case "watch":
		code = cmdWatch()
	case "-h", "--help", "help":
		fmt.Println("routine-mcp [serve|sync [--force]|list|stats|watch]")
	default:
		fmt.Fprintf(os.Stderr, "unknown command: %s\n", cmd)
		code = 2
	}
	os.Exit(code)
}
