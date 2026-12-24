CC ?= cc
PREFIX ?= /usr/local
CPPFLAGS += -D_GNU_SOURCE -Iinclude -Ivendor/cJSON -DCJSON_NESTING_LIMIT=80
CFLAGS ?= -O2 -g
CFLAGS += -std=c11 -Wall -Wextra -Wpedantic -Wformat=2
LDLIBS += -lcurl -lsqlite3 -lcrypto -lutf8proc -lz -lm
COMMON = build/json.o build/cJSON.o
RUNTIME = $(COMMON) $(addprefix build/,context.o validate.o runtime.o resources.o peer.o worker.o operations.o model.o sandbox.o repository.o cli.o)
PROGRAMS = build/agentos build/agentosd build/agentctl build/text-review
all: $(PROGRAMS)

build:
	mkdir -p $@
build/%.o: src/%.c include/agentos.h vendor/cJSON/cJSON.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@
build/cJSON.o: vendor/cJSON/cJSON.c vendor/cJSON/cJSON.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@
build/agentos: build/main.o build/daemon.o build/control.o $(RUNTIME)
	$(CC) $(LDFLAGS) $^ $(LDLIBS) -o $@
build/agentosd build/agentctl: build/agentos
	ln -sf agentos $@
build/text-review: examples/text_review.c $(COMMON)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) -lcrypto -lutf8proc -lm -o $@
build/test-runtime: tests/runtime.c $(RUNTIME)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
build/test-integration: tests/integration.c $(COMMON)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
test: all build/test-runtime build/test-integration
	build/test-runtime
	build/test-integration
	printf 'Straße\nTest\nSTRASSE\n' | build/text-review - | grep -F '[[1,3]]'
bench: all
	build/agentos run examples/team_review.json --workers 1 --policy adaptive
install: all
	install -d $(DESTDIR)$(PREFIX)/bin
	install -m 755 build/agentos build/text-review $(DESTDIR)$(PREFIX)/bin/
	ln -sf agentos $(DESTDIR)$(PREFIX)/bin/agentosd
	ln -sf agentos $(DESTDIR)$(PREFIX)/bin/agentctl
clean:
	rm -rf build
.PHONY: all clean test bench install
