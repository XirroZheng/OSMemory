// Gather only requested collectors once. No HTTP listener, scrape loop or TSDB.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"math"
	"os"
	"strings"

	"github.com/alecthomas/kingpin/v2"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/node_exporter/collector"
)

type sample struct {
	Labels map[string]string `json:"labels"`
	Value  float64           `json:"value"`
}

type family struct {
	Group   string   `json:"group"`
	Kind    string   `json:"kind"`
	Help    string   `json:"help"`
	Samples []sample `json:"samples"`
}

func main() {
	if _, err := kingpin.CommandLine.Parse(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	collector.DisableDefaultCollectors()
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	var groups []string
	for _, arg := range os.Args[1:] {
		group, ok := strings.CutPrefix(arg, "--collector.")
		if ok && !strings.ContainsAny(group, ".=") {
			groups = append(groups, group)
		}
	}
	result := map[string]family{}
	errors := map[string]string{}
	for _, group := range groups {
		reader, err := collector.NewNodeCollector(logger, group)
		if err != nil {
			errors[group] = err.Error()
			continue
		}
		reg := prometheus.NewRegistry()
		reg.MustRegister(reader)
		metrics, err := reg.Gather()
		if err != nil {
			// Registry errors can contain full label sets and observed values.
			errors[group] = "partial gather (duplicate or invalid samples)"
		}
		for _, m := range metrics {
			name := m.GetName()
			if name == "node_scrape_collector_success" {
				if m.Metric[0].GetGauge().GetValue() == 0 {
					errors[group] = "collector returned no data or failed"
				}
				continue
			}
			if name == "node_scrape_collector_duration_seconds" {
				continue
			}
			f := family{Group: group, Kind: m.GetType().String(), Help: m.GetHelp()}
			for _, metric := range m.Metric {
				var value float64
				switch {
				case metric.Counter != nil:
					value = metric.Counter.GetValue()
				case metric.Gauge != nil:
					value = metric.Gauge.GetValue()
				case metric.Untyped != nil:
					value = metric.Untyped.GetValue()
				default:
					errors[group] = "unsupported metric type: " + m.GetType().String()
					continue
				}
				if math.IsNaN(value) || math.IsInf(value, 0) {
					errors[group] = "non-finite value: " + name
					continue
				}
				labels := map[string]string{}
				for _, l := range metric.Label {
					labels[l.GetName()] = l.GetValue()
				}
				f.Samples = append(f.Samples, sample{labels, value})
			}
			if len(f.Samples) > 0 {
				result[name] = f
			}
		}
	}
	if err := json.NewEncoder(os.Stdout).Encode(map[string]any{"metrics": result, "errors": errors}); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
