# Prezentacja - Generacja Ruchu

### 0. Topologia

```text
                    +--------------------------+
                    |      Kontroler Ryu       |
                    |     simple_switch_13     |
                    +------------+-------------+
                                 :
                                 : OpenFlow 1.3
                                 :
                       ( S1, S2, S3, S4, S5 )


        +------------------+           +------------------+
        |     client1      |           |     client2      |
        |     10.0.0.1     |           |     10.0.0.2     |
        |     load.py      |           |     load.py      |
        +--------+---------+           +---------+--------+
                 |                               |
                 +---------------+---------------+
                                 |
                    +------------+-------------+
                    |         S1 - OVS         |   Core
                    |     Learning switch      |
                    +------------+-------------+
                                 |
                +----------------+----------------+
                |                                 |
     +----------+----------+           +----------+----------+
     |       S2 - OVS      |           |       S3 - OVS      |
     |   Learning switch   |           |   Learning switch   |
     +----------+----------+           +----------+----------+
                |                                 |   Distribution
                |                                 |
     +----------+----------+           +----------+----------+
     |       S4 - OVS      |           |       S5 - OVS      |
     |   Learning switch   |           |   Learning switch   |
     +----------+----------+           +----------+----------+
                |                                 |   Access
        +-------+-------+                 +-------+-------+
        |               |                 |               |
+-------+------+ +------+-------+ +-------+------+ +------+-------+
|   server1    | |   server2    | |   server3    | |   server4    |
|  10.0.0.11   | |  10.0.0.12   | |  10.0.0.13   | |  10.0.0.14   |
| Flask :8080  | | Flask :8080  | | Flask :8080  | | Flask :8080  |
+--------------+ +--------------+ +--------------+ +--------------+

           +-------------------------------------------+
           |          Monitoring: docker stats         |
           +-------------------------------------------+
```

Topologia sieci składa się z trzech warstw:

- **Core** – przełącznik S1, do którego podłączeni są klienci.
- **Distribution** – przełączniki S2 i S3.
- **Access** – przełączniki S4 i S5, do których podłączone są serwery.

Elementy topologii:
- 2 kontenery klientów (`client1`, `client2`) generujących obciążenie (`load.py`).
- 5 przełączników (`S1–S5`) Open vSwitch (OVS).
- 4 kontenery serwerów (`server1–server4`) z aplikacją Flask na porcie `8080`.
- Zewnętrzny kontroler SDN Ryu (`simple_switch_13`).
- Komunikacja kontrolera z przełącznikiem poprzez OpenFlow 1.3.

### 1. Zbudowanie obrazów klienta i serwera

```bash
cd Images

sudo docker build -t sdn-server:1.0 \
    -f server/Dockerfile.server server

sudo docker build -t sdn-client:1.0 \
    -f client/Dockerfile.client client

cd ../prezentacja

sudo docker build -t sdn-controller:1.0 \
    -f controller/Dockerfile.controller controller

cd ..

sudo docker images
```

### 2. Uruchomienie kontenera kontrolera

#### Terminal 1:
```bash

sudo docker run -d \
    --name ryu-controller \
    -p 127.0.0.1:6653:6653 \
    sdn-controller:1.0

```

Logi generowane kontroler można podejrzeć komendą: `sudo docker logs -f ryu-controller`.

### 3. Uruchomienie topologii

#### Terminal 2:

Z poziomu katalogu `SSP-load-balancer/prezentacja`:
```bash
sudo /home/altgreg/Documents/SSP/venv/bin/python3 demo_topology.py
```

Scieżka `/home/altgreg/Documents/SSP/venv` to ścieżka do venva stworzonego przy konfiguracji Containernet.


### 4. Sprawdzenie poprawności konfiguracji:

Z poziomu konsoli Containernet wykonaj:

```bash
nodes

net

pingall
```
W przypadku poprawnej konfiguracji powinniśmy otrzymać 100% udanych pingów.

Następnie sprawdź działanie aplikacji HTTP nas serwerach.

```bash
client1 curl http://10.0.0.11:8080/health
```

```bash
client1 curl http://10.0.0.12:8080/health
```
```bash
client1 curl http://10.0.0.13:8080/health
```
```bash
client1 curl http://10.0.0.14:8080/health
```

Oczekiwana odpowiedź:

```json
{
    "server_id": "server1",
    "status": "ok"
}
```

Jeśli server nie odpowiada można sprawdzić logi: 

```bash
server1 cat /tmp/server.log
```

### 5. Monitoring zasobów kontenerów

#### Terminal 3:

```bash

sudo docker stats

sudo docker ps

sudo docker stats mn.server1 mn.server2 mn.server3 mn.server4
```

Wykonanie powyższej komendy pozwoli nam zobaczyć aktualizowane na bieżąco informacje o CPU, pamięci RAM, ruchu sieciowym i operacjach dyskowych.

### 6. Test narzędzia

#### Test 1 - pojedyncze żądanie obciążające serwer

W konsoli Containernet:
```bash
client1 curl -s "http://10.0.0.11:8080/work?cpu_ms=80&mem_mb=32&io_kb=1024&sleep_ms=100&response_kb=0" | python3 -m json.tool
```

Oczekiwany wynik:

Serwer zwraca HTTP 200, poprawny identyfikator oraz wartości parametrów przekazanych w URL. Pole processing_ms przedstawia czas wykonania pracy po stronie aplikacji.

#### Test 2 – porównanie profili LD i SD

W konsoli Containernet:

Klient 1 – profil LD:
```bash
client1 python3 /app/load.py --url http://10.0.0.11:8080/work --profile ld --duration 60 --rps 8 --concurrency 10 --output /results/ld.csv --summary /results/ld.json > /results/ld.log 2>&1 &
```

Klient 2 – profil SD:
```bash
client2 python3 /app/load.py --url http://10.0.0.12:8080/work --profile sd --duration 60 --rps 8 --concurrency 10 --output /results/sd.csv --summary /results/sd.json > /results/sd.log 2>&1 &
```

Oczekiwany wynik:

Serwer 1 powinien wykazywać wyraźnie większe wykorzystanie CPU niż serwer 2. W obu przypadkach oczekujemy około 480 żądań, o ile generator utrzyma zadane RPS.

#### Test 3 – obciążenia RAM

W kodzie pamięć jest alokowana tylko na czas obsługi żądania. Dlatego krótkie żądania mogą zostać pominięte przez chwilowy pomiar `docker stats`.

Wykorzystujemy parametr sleep_ms, aby przedłużyć czas utrzymywania zaalokowanej pamięci.

W konsoli Containernet:
```bash
client1 python3 /app/load.py --url http://10.0.0.11:8080/work --cpu-ms 0 --mem-mb 128 --io-kb 0 --sleep-ms 1200 --duration 40 --rps 2 --concurrency 2 --output /results/memory.csv --summary /results/memory.json
```

Oczekiwany wynik:

Widoczny wzrost wykorzystania pamięci w docker stats oraz memory_current_bytes.
Dwa jednocześnie wykonywane żądania mogą zajmować 256 MiB RAM. Test wykonujemy na serwerze 1, który ma limit 512 MiB.

### Test 4 - obciążenie dysku

W konsoli Containernet:

```bash
client1 curl -s http://10.0.0.11:8080/stats | python3 -m json.tool

client1 python3 /app/load.py --url http://10.0.0.11:8080/work --cpu-ms 0 --mem-mb 0 --io-kb 8192 --duration 60 --rps 5 --concurrency 4 --output /results/disk.csv --summary /results/disk.json

client1 curl -s http://10.0.0.11:8080/stats | python3 -m json.tool
```

Oczekiwany wynik:

Wzrost wartości io_write_bytes oraz io_write_ops. Powinien być również widoczny przyrost BLOCK I/O w docker stats.

### Test 5 – porównanie wydajności mocniejszego i słabszego serwera

W konsoli Containernet:

Serwer 1 - mocniejszy:
```bash
client1 python3 /app/load.py --url http://10.0.0.11:8080/work --profile ld --duration 60 --rps 10 --concurrency 10 --output /results/fast.csv --summary /results/fast.json &
```

Serwer 3 - słabszy:
```bash
client2 python3 /app/load.py --url http://10.0.0.13:8080/work --profile ld --duration 60 --rps 10 --concurrency 10 --output /results/slow.csv --summary /results/slow.json &
```

| Parametr                                | server1 | server3    |
|-----------------------------------------|--------:|-----------:|
| Przydzielony CPU                        | 1 rdzeń | 0,5 rdzenia |
| RAM                                     | 512 MiB | 256 MiB    |
| Czas CPU na żądanie                     | 80 ms   | 80 ms      |
| Docelowe RPS                            | 10      | 10         |
| Teoretyczny limit RPS wynikający z CPU   | 12,5    | 6,25       |

Oczekiwany wynik:

Słabszy serwer powinien osiągać większe opóźnienie. Można również zaobserwować wzrost cpu_nr_throttled.

### Test 6 - sprawdzenie działania endpointu /stats

W terminalu nr.4:

```bash
sudo watch -n 1 'docker exec mn.client2 curl -s http://10.0.0.11:8080/stats | python3 -m json.tool'
```

Oczekiwany wynik:

Poniższe wartości.

| Pole                   | Znaczenie                                      |
|------------------------|------------------------------------------------|
| `timestamp`            | Czas pomiaru, w sekundach                       |
| `cpu_quota_cores`      | Limit CPU wyrażony w rdzeniach                  |
| `cpu_usage_usec`       | Narastający czas wykorzystania CPU              |
| `cpu_nr_throttled`     | Liczba okresów ograniczania CPU                 |
| `cpu_throttled_usec`   | Narastający czas ograniczania CPU               |
| `memory_current_bytes` | Aktualne wykorzystanie pamięci                  |
| `memory_limit_bytes`   | Limit pamięci                                  |
| `io_read_bytes`        | Narastająca liczba odczytanych bajtów           |
| `io_write_bytes`       | Narastająca liczba zapisanych bajtów            |
| `io_read_ops`          | Liczba operacji odczytu                         |
| `io_write_ops`         | Liczba operacji zapisu                          |
| `io_available`         | Dostępność co najmniej jednego licznika I/O     |
| `delay_ms`             | ---                   |
| `resp_time_ms`         | ---           |
| `work_samples`         | Liczba zadań obsłużonych przez danego workera   |


### Test 7 - obciążenie sieci

W konsoli Containernet:

```bash
client1 python3 /app/load.py --url http://10.0.0.11:8080/work --cpu-ms 0 --mem-mb 0 --io-kb 0 --response-kb 256 --duration 30 --rps 4 --concurrency 10 --output /results/network.csv --summary /results/network.json
```

Przy odpowiedzi zawierającej 256 KiB danych i 4 RPS serwer będzie próbował przesyłać około 8 Mb/s.

Oczekiwany wynik:

Wzrost opóźnień i osiągnięcie mniejszej przepustowości niż docelowe 4 RPS.

### 7. Zakonczenie prezentacji

W konsoli Containernet:

```bash
exit
```

Następnie w terminalu 1 wykonaj Ctrl + C, jeśli oglądałeś logi i następnie:

```bash
sudo docker rm -f ryu-controller
```

Aby wyczyścić pozostałości po Containernet należy wykonać:

```bash
sudo /home/altgreg/Documents/SSP/venv/bin/mn -c
```

Scieżka `/home/altgreg/Documents/SSP/venv` to ścieżka do venva stworzonego przy konfiguracji Containernet.

Aby zakończyć podgląd zasobów z `docker stats` w terminalu 3 wykonaj Ctrl + C.