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
- Zewnętrznego kontrolera SDN Ryu (`simple_switch_13`).
- Komunikacji kontrolera z przełącznikiem poprzez OpenFlow 1.3.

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

Logi generowane kontroler można podejrzeć komendą: `sudo docker logs -f ryu-controller`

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

Następnie sprawdź działanie aplikacji HTTP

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

# można sprawdzić nazwy kontenerów
sudo docker ps

sudo docker stats mn.server1 mn.server2 mn.server3 mn.server4
```

Wykonanie powyższej komendy pozwoli nam zobaczyć aktualizowane na bieżąco informacje o CPU, pamięci RAM, ruchu sieciowym i operacjach dyskowych.

### 6. Test narzędzia

#### Test 1 - pojedyncze żądanie obciążające serwer

W konsoli Containernet:
```bash
client1 curl -s "http://10.0.0.11:8080/work?cpu_ms=80&mem_mb=32"
```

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

#### Test 3 – obciążenia RAM

W kodzie pamięć jest alokowana tylko na czas obsługi żądania. Dlatego krótkie żądania mogą zostać pominięte przez chwilowy pomiar `docker stats`.

Wykorzystujemy parametr sleep_ms, aby przedłużyć czas utrzymywania zaalokowanej pamięci.

W konsoli Containernet:
```bash
client1 python3 /app/load.py --url "http://10.0.0.11:8080/work?sleep_ms=1200" --cpu-ms 10 --mem-mb 128 --duration 40 --rps 1 --concurrency 2 --output /results/memory.csv
```

### Test 4 – porównanie wydajności mocniejszego i słabszego serwera

W konsoli Containernet:

Serwer 1 - mocniejszy:
```bash
client1 python3 /app/load.py --url http://10.0.0.11:8080/work --profile ld --duration 60 --rps 10 --concurrency 10 --output /results/fast.csv --summary /results/fast.json &
```

Serwer 3 - słabszy:
```bash
client2 python3 /app/load.py --url http://10.0.0.13:8080/work --profile ld --duration 60 --rps 10 --concurrency 10 --output /results/slow.csv --summary /results/slow.json &
```

### Test 5 - sprawdzenie działania endpointu /stats

W konsoli Containernet:
```bash
client1 curl -s http://10.0.0.11:8080/stats | python3 -m json.tool
```

| Pole                   | Znaczenie                                    |
| ---------------------- | -------------------------------------------- |
| `cpu_quota_cores`      | Przydzielone zasoby CPU                      |
| `cpu_usage_usec`       | Narastający czas wykorzystania procesora     |
| `cpu_nr_throttled`     | Liczba okresów ograniczania CPU              |
| `memory_current_bytes` | Aktualne zużycie RAM                         |
| `memory_limit_bytes`   | Limit pamięci                                |
| `delay_ms`             | Wygładzony czas przetwarzania                |
| `work_samples`         | Licznik obsłużonych zadań w danym workerze   |


### 7. Zakonczenie prezentacji

W konsoli Containernet:
```bash
exit
```

Następnie w terminalu 1 wykonaj Ctrl + C jeśli oglądałeś logi i następnie:

```bash
sudo docker stop ryu-controller
sudo docker rm ryu-controller
```

Aby wyczyścić pozostałości po Containernet należy wykonać:

```bash
sudo /home/altgreg/Documents/SSP/venv/bin/mn -c
```

Scieżka `/home/altgreg/Documents/SSP/venv` to ścieżka do venva stworzonego przy konfiguracji Containernet.

Aby zakończyć podgląd zasobów z `docker stats` w terminalu 3 wykonaj Ctrl + C.