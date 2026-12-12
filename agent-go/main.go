package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"time"
)

type Job struct {
	ID     string `json:"id"`
	Copies int    `json:"copies"`
	Pages  int    `json:"pages"`
	Name   string `json:"name"`
}
type Cfg struct {
	Server  string `json:"server"`
	Token   string `json:"token"`
	Printer string `json:"printer"`
	Poll    int    `json:"poll"`
}

func findSumatra(base string) string {
	for _, c := range []string{
		filepath.Join(base, "SumatraPDF.exe"),
		filepath.Join(os.Getenv("PROGRAMFILES"), "SumatraPDF", "SumatraPDF.exe"),
		filepath.Join(os.Getenv("LOCALAPPDATA"), "SumatraPDF", "SumatraPDF.exe"),
	} {
		if _, e := os.Stat(c); e == nil {
			return c
		}
	}
	if p, e := exec.LookPath("SumatraPDF.exe"); e == nil {
		return p
	}
	return ""
}

func report(cfg Cfg, cl *http.Client, id, state, msg string) {
	b, _ := json.Marshal(map[string]string{"state": state, "msg": msg})
	req, _ := http.NewRequest("POST", cfg.Server+"/agent/status/"+id, bytes.NewReader(b))
	req.Header.Set("X-Agent-Token", cfg.Token)
	req.Header.Set("Content-Type", "application/json")
	if r, e := cl.Do(req); e == nil {
		r.Body.Close()
	}
}

func main() {
	exe, _ := os.Executable()
	base := filepath.Dir(exe)
	cb, e := os.ReadFile(filepath.Join(base, "config.json"))
	if e != nil {
		fmt.Println("config.json не найден рядом с exe")
		fmt.Scanln()
		os.Exit(1)
	}
	var cfg Cfg
	json.Unmarshal(cb, &cfg)
	if cfg.Poll <= 0 {
		cfg.Poll = 10
	}
	cl := &http.Client{Timeout: 60 * time.Second}
	sum := findSumatra(base)
	if sum == "" {
		fmt.Println("SumatraPDF.exe не найден рядом с exe")
		fmt.Scanln()
		os.Exit(1)
	}
	fmt.Println("PrintAgent(Go) запущен:", cfg.Server)
	for {
		req, _ := http.NewRequest("GET", cfg.Server+"/agent/jobs", nil)
		req.Header.Set("X-Agent-Token", cfg.Token)
		resp, e := cl.Do(req)
		if e != nil {
			time.Sleep(time.Duration(cfg.Poll) * time.Second)
			continue
		}
		var jobs []Job
		json.NewDecoder(resp.Body).Decode(&jobs)
		resp.Body.Close()
		for _, j := range jobs {
			fmt.Println("Печатаю:", j.Name, "копий:", j.Copies)
			report(cfg, cl, j.ID, "printing", "")
			reqF, _ := http.NewRequest("GET", cfg.Server+"/agent/file/"+j.ID, nil)
			reqF.Header.Set("X-Agent-Token", cfg.Token)
			r2, e := cl.Do(reqF)
			if e != nil {
				report(cfg, cl, j.ID, "error", e.Error())
				continue
			}
			if r2.StatusCode != 200 {
				body, _ := io.ReadAll(r2.Body)
				r2.Body.Close()
				report(cfg, cl, j.ID, "error", fmt.Sprintf("download http %d: %s", r2.StatusCode, string(body)))
				continue
			}
			tmp := filepath.Join(os.TempDir(), "pb_"+j.ID+".pdf")
			f, _ := os.Create(tmp)
			io.Copy(f, r2.Body)
			f.Close()
			r2.Body.Close()
			args := []string{"-print-settings", fmt.Sprintf("%dx", j.Copies), "-exit-when-done"}
			if cfg.Printer != "" {
				args = append(args, "-print-to", cfg.Printer)
			} else {
				args = append(args, "-print-to-default")
			}
			args = append(args, tmp)
			out, e := exec.Command(sum, args...).CombinedOutput()
			if e != nil {
				report(cfg, cl, j.ID, "error", string(out)+" "+e.Error())
			} else {
				report(cfg, cl, j.ID, "done", fmt.Sprintf("%d стр x %d копий", j.Pages, j.Copies))
			}
			os.Remove(tmp)
		}
		time.Sleep(time.Duration(cfg.Poll) * time.Second)
	}
}
