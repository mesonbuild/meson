package main

import "local:localmath"
import "generated:generatedmath"
import "subsource:submath"

main :: proc() {
	assert(localmath.answer + generatedmath.answer + submath.answer == 42)
}
