package main

import "io"

const instrStart, instrEnd = "<!-- mcm-engine:start -->", "<!-- mcm-engine:end -->"

func instrBlockText() string { return "" }

func instructTo(io.Reader, io.Writer, io.Writer, string, bool, []string) int { return 0 }
