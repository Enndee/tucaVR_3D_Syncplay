#!/bin/sh
set -eu
lib=$(find /cache/gradle/wrapper/dists/gradle-8.7-bin -type d -path '*/gradle-8.7/lib' | head -1)
test -f "$lib/kotlin-compiler-embeddable-1.9.22.jar"
test -f "$lib/junit-4.13.2.jar"
echo "Compiler and JUnit present: $lib"
java -cp "$lib/*" org.jetbrains.kotlin.cli.jvm.K2JVMCompiler -no-stdlib -no-reflect \
    -classpath "$lib/kotlin-stdlib-1.9.22.jar:$lib/junit-4.13.2.jar" \
    -d /tmp/barrier-tests \
    /project/app/src/main/java/com/tucavr/sync/BarrierRequestIds.kt \
    /project/app/src/test/java/com/tucavr/sync/BarrierRequestIdAllocatorTest.kt
java -cp "/tmp/barrier-tests:$lib/*" org.junit.runner.JUnitCore com.tucavr.sync.BarrierRequestIdAllocatorTest