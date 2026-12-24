CC ?= cc
PREFIX ?= /usr/local
CPPFLAGS += -D_GNU_SOURCE -Iinclude -Ivendor/cJSON -DCJSON_NESTING_LIMIT=80
CFLAGS ?= -O2 -g
CFLAGS += -std=c11 -Wall -Wextra -Wpedantic -Wformat=2
LDLIBS += -lcrypto -lutf8proc -lm
COMMON = build/json.o build/cJSON.o
all: build/text-review

build:
	mkdir -p $@
build/%.o: src/%.c include/agentos.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@
build/cJSON.o: vendor/cJSON/cJSON.c vendor/cJSON/cJSON.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@
build/text-review: examples/text_review.c $(COMMON)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
test: all
	printf 'Straße\nTest\nSTRASSE\n' | build/text-review - | grep -F '[[1,3]]'
bench: all
	build/text-review README.md >/dev/null
clean:
	rm -rf build
.PHONY: all clean test bench
