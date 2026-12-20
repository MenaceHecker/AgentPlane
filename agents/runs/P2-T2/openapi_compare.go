//go:build ignore

// openapi_compare reports whether two OpenAPI documents are equal after removing only info.description.
// usage: go run openapi_compare.go BASELINE.yaml CANDIDATE.yaml   (exit 0 equal, 1 different, 2 error)
package main

import (
	"fmt"
	"os"
	"reflect"

	"sigs.k8s.io/yaml"
)

func load(path string) map[string]any {
	raw, err := os.ReadFile(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	var doc map[string]any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	info, ok := doc["info"].(map[string]any)
	if !ok {
		fmt.Fprintln(os.Stderr, "no info object")
		os.Exit(2)
	}
	delete(info, "description")
	return doc
}

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: openapi_compare BASELINE CANDIDATE")
		os.Exit(2)
	}
	if reflect.DeepEqual(load(os.Args[1]), load(os.Args[2])) {
		fmt.Println("openapi equal apart from info.description")
		return
	}
	fmt.Println("openapi DIFFERS beyond info.description")
	os.Exit(1)
}
