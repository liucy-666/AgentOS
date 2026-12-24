CC ?= cc
PREFIX ?= /usr/local
CPPFLAGS += -D_GNU_SOURCE -Iinclude -Ivendor/cJSON -DCJSON_NESTING_LIMIT=80
CFLAGS ?= -O2 -g
CFLAGS += -std=c11 -Wall -Wextra -Wpedantic -Wformat=2
LDLIBS += -lcurl -lsqlite3 -lcrypto -lutf8proc -lz -lm
COMMON = build/json.o build/cJSON.o
TRACES = benchmarks/trace.c benchmarks/telecom.c benchmarks/retail.c benchmarks/trace.h
RUNTIME = $(COMMON) $(addprefix build/,context.o validate.o runtime.o priority.o inference.o resources.o peer.o worker.o operations.o model.o sandbox.o tool_output.o repository.o cli.o)
PROGRAMS = build/agentos build/agentosd build/agentctl build/text-review build/agentbench build/agentreport
all: $(PROGRAMS) build/libagentos.a build/client-demo

build:
	mkdir -p $@
build/%.o: src/%.c include/agentos.h include/agentos_client.h vendor/cJSON/cJSON.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@
build/cJSON.o: vendor/cJSON/cJSON.c vendor/cJSON/cJSON.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@
build/libagentos.a: build/client.o $(COMMON)
	$(AR) rcs $@ $^
build/client-demo: examples/client.c build/libagentos.a
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) -lcrypto -lutf8proc -lm -o $@
build/agentos: build/main.o build/daemon.o build/control.o build/client.o $(RUNTIME)
	$(CC) $(LDFLAGS) $^ $(LDLIBS) -o $@
build/agentosd build/agentctl: build/agentos
	ln -sf agentos $@
build/text-review: examples/text_review.c $(COMMON)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) -lcrypto -lutf8proc -lm -o $@
build/test-runtime: tests/runtime.c $(RUNTIME)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
build/test-inference: tests/inference.c $(RUNTIME)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
build/test-priority: tests/priority.c $(RUNTIME)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
build/test-tools: tests/tools.c $(RUNTIME)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
build/test-integration: tests/integration.c build/libagentos.a
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) $(LDLIBS) -o $@
build/test-traces: tests/traces.c $(TRACES) $(RUNTIME)
	$(CC) $(CPPFLAGS) -Ibenchmarks $(CFLAGS) $(filter-out %.h,$^) $(LDFLAGS) $(LDLIBS) -o $@
console:
	node scripts/pack-console.cjs
test-console: console
	node --check console/app.js
	node tests/console.cjs
	node tests/console-view.cjs
test: all build/test-runtime build/test-priority build/test-inference build/test-traces build/test-integration build/test-tools
	build/test-runtime
	build/test-priority
	build/test-inference
	build/test-tools
	build/test-traces
	build/test-integration
	@if command -v node >/dev/null && node -e 'process.exit(parseInt(process.versions.node) < 18 ? 1 : 0)'; then $(MAKE) test-console; fi
	printf 'Straße\nTest\nSTRASSE\n' | build/text-review - | grep -F '[[1,3]]'
build/agentreport: benchmarks/report.c $(COMMON)
	$(CC) $(CPPFLAGS) $(CFLAGS) $^ $(LDFLAGS) -lcrypto -lutf8proc -lm -o $@
build/agentbench: benchmarks/bench.c $(TRACES) $(RUNTIME)
	$(CC) $(CPPFLAGS) $(CFLAGS) $(filter-out %.h,$^) $(LDFLAGS) $(LDLIBS) -o $@
bench: all
	build/agentbench context
	build/agentbench context --no-compression
	build/agentbench peer --workers 1 --memory-mib 96 --repeat 4
	build/agentbench pressure
	build/agentbench priority --priority-inheritance off
	build/agentbench priority --priority-inheritance on
	build/agentbench inference --kv-routing off --repeat 10
	build/agentbench inference --kv-routing last --repeat 10
	build/agentbench inference --kv-routing on --repeat 10
	build/agentbench repair > build/summary.jsonl
	build/agentreport csv build/summary.jsonl
	build/agentreport html build/summary.jsonl > build/summary.html
traces: all
	bash scripts/fetch-traces.sh
	build/agentbench telecom --workers 1 --concurrency 4
	build/agentbench retail --concurrency 2
	build/agentbench retail --trial 1 --concurrency 2
install: all
	install -d $(DESTDIR)$(PREFIX)/bin $(DESTDIR)$(PREFIX)/lib $(DESTDIR)$(PREFIX)/include
	install -m 644 build/libagentos.a $(DESTDIR)$(PREFIX)/lib/
	install -m 644 include/agentos_client.h $(DESTDIR)$(PREFIX)/include/
	install -m 755 build/agentos build/agentbench build/agentreport build/text-review $(DESTDIR)$(PREFIX)/bin/
	ln -sf agentos $(DESTDIR)$(PREFIX)/bin/agentosd
	ln -sf agentos $(DESTDIR)$(PREFIX)/bin/agentctl
clean:
	rm -rf build
.PHONY: all clean test bench traces install console test-console
