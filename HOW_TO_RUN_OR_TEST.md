### Prep

```sh
multipass shell ssp-lb # not for Linux
cd ~/SSP-load-balancer && source ./activate-ssp.sh
sudo docker build -t sdn-server:1.0 -f Images/server/Dockerfile.server Images/server
sudo docker build -t sdn-client:1.0 -f Images/client/Dockerfile.client Images/client
sudo docker build -t ssp-ryu:1.0 -f controller/Dockerfile controller
```

### Start the Ryu controller (shell 1)

```sh
cd ~/SSP-load-balancer && source ./activate-ssp.sh # not for Linux
ryu-manager --ofp-tcp-listen-port 6653 controller/app.py
# OR
# Note: check the volume path and edit if needed
sudo docker run --rm -it --network host \
  -v /home/ubuntu/SSP-load-balancer:/work \
  -w /work/controller \
  -e PYTHONPATH=/work \
  ssp-ryu:1.0 \
  ryu-manager --ofp-tcp-listen-port 6653 app.py
```

### Start the topologu (shell 2)

```sh
cd ~/SSP-load-balancer && source ./activate-ssp.sh # not for Linux
sudo -E env PATH=$PATH mn -c # run this before starting the controller
sudo -E env PATH=$PATH python3 topology.py
```


### Test request

```
containernet> h_client1 curl -sS http://10.0.0.100:8080/health
containernet> h_client1 curl -sS 'http://10.0.0.100:8080/work?cpu_ms=80&mem_mb=32'
```

### Test different load profiles

```
containernet> h_client1 python3 /app/load.py --url 'http://10.0.0.100:8080/work' --profile ld --duration 15 --rps 5 --concurrency 4 --output '' --summary /tmp/ld.json
containernet> h_client1 python3 /app/load.py --url 'http://10.0.0.100:8081/work' --profile sd --duration 15 --rps 10 --concurrency 8 --output '' --summary /tmp/sd.json
```

Note: we can uncomment overridden server configs in topology.yaml where one has much more resources and rerun this step. While standard servers config gives equal number of requests to each server. After uncommenting the first server will have more resources and the results will look like this:

```json
 "responses_by_server_id": {
    "h_server1": 117,
    "h_server2": 13,
    "h_server3": 9,
    "h_server4": 11
  }
```