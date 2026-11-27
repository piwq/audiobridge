# Инструменты для проверки без телефона

`jvm-client/Harness.kt` это клиент на том же ядре (`android/.../core`), что и приложение,
только вместо динамика и микрофона файлы и генераторы тона (медиа 440 Гц, микрофон 1000 Гц).
Умеет имитировать дрейф часов телефона.

Сборка (нужен kotlinc, например из Android Studio или `sdk install kotlin`):

```sh
cd android/app/src/main/java
javac -d /tmp/ab/concentus $(find org/concentus -name '*.java')
kotlinc -cp /tmp/ab/concentus -d /tmp/ab/core dev/audiobridge/core/*.kt
kotlinc -cp /tmp/ab/concentus:/tmp/ab/core -d /tmp/ab/harness ../../../../../tools/jvm-client/Harness.kt
export HARNESS_CP=$(dirname $(which kotlinc))/../lib/kotlin-stdlib.jar:/tmp/ab/concentus:/tmp/ab/core:/tmp/ab/harness
```

Проверки:

```sh
java -cp $HARNESS_CP HarnessKt discover                  # поиск демона в сети
tools/e2e/e2e.sh 30 300                                    # все три потока, телефон спешит на 300 ppm
python3 tools/e2e/badnet.py 48400 48321 0.03 5 &           # «плохой Wi-Fi»: 3% потерь, джиттер, задержки
tools/e2e/e2e.sh 30 0 48400                                # то же самое через него
cd pc && python3 -m unittest discover -s tests             # симуляция jitter-буфера
```

`analyze.py` проверяет, что на выходе нужный тон, без провалов и посторонних частот.
Микрофон в «плохом Wi-Fi» проседает на каждой потере: речевой режим Opus восстанавливает
речь (FEC), а не чистый тон, на настоящем голосе это не слышно.
