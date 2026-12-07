// hu-tproxy: runs on the Surface (root, started by hu-phonelink). Sends the head
// unit's internet traffic through the phone's SOCKS5 proxy (hu-link), which
// hu-phonelink makes reachable at 127.0.0.1:1080 with `adb forward`.
//
//   TCP  nftables redirects outgoing connections (host and Waydroid) to -listen;
//        the original destination is read back with SO_ORIGINAL_DST and the
//        connection is relayed through SOCKS5.
//   DNS  nftables redirects UDP port 53 to -dns; each query is answered over TCP
//        (through SOCKS5) by a public resolver, with a small TTL cache.
//   Other UDP is not carried (apps fall back from QUIC to TCP).
//
// Only the Surface itself and the Waydroid bridge are served.
//
// Build (from the Mac):  cd system/phonelink/surface && GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -o hu-tproxy
package main

import (
	"encoding/binary"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"strings"
	"sync"
	"syscall"
	"time"
)

var (
	socksAddr = flag.String("socks", "127.0.0.1:1080", "phone SOCKS5 proxy (adb forward)")
	tcpListen = flag.String("listen", "0.0.0.0:12345", "transparent TCP listen address")
	// DNS replies must leave from the exact address the query was redirected to, or
	// conntrack cannot undo the redirect: so one socket per address, not 0.0.0.0.
	dnsListen = flag.String("dns", "127.0.0.1:15353,192.168.240.1:15353", "DNS (UDP) listen addresses")
	upstreams = flag.String("dns-upstream", "1.1.1.1:53,8.8.8.8:53", "DNS servers, queried over TCP")
)

// Clients allowed to use the relay: the Surface itself and Waydroid.
var allowed = []*net.IPNet{mustCIDR("127.0.0.0/8"), mustCIDR("192.168.240.0/24")}

func mustCIDR(s string) *net.IPNet { _, n, _ := net.ParseCIDR(s); return n }

func isAllowed(a net.Addr) bool {
	var ip net.IP
	switch v := a.(type) {
	case *net.TCPAddr:
		ip = v.IP
	case *net.UDPAddr:
		ip = v.IP
	}
	for _, n := range allowed {
		if n.Contains(ip) {
			return true
		}
	}
	return isLocalIP(ip)
}

// A redirected connection from the Surface itself keeps its original source
// address (Wi-Fi, Tailscale, ...), so any of the host's own addresses is allowed.
// (Packets from outside claiming one of them are dropped as martians.)
var (
	localMu   sync.Mutex
	localIPs  map[string]bool
	localRead time.Time
)

func isLocalIP(ip net.IP) bool {
	localMu.Lock()
	defer localMu.Unlock()
	if time.Since(localRead) > 10*time.Second {
		localIPs = map[string]bool{}
		if addrs, err := net.InterfaceAddrs(); err == nil {
			for _, a := range addrs {
				if n, ok := a.(*net.IPNet); ok {
					localIPs[n.IP.String()] = true
				}
			}
		}
		localRead = time.Now()
	}
	return localIPs[ip.String()]
}

func main() {
	flag.Parse()
	for _, a := range strings.Split(*dnsListen, ",") {
		go serveDNS(a)
	}
	ln, err := net.Listen("tcp4", *tcpListen)
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("hu-tproxy: TCP %s, DNS %s, via SOCKS5 %s", *tcpListen, *dnsListen, *socksAddr)
	for {
		c, err := ln.Accept()
		if err != nil {
			log.Fatal(err)
		}
		go handleTCP(c.(*net.TCPConn))
	}
}

// ---------- TCP ----------

func handleTCP(c *net.TCPConn) {
	defer c.Close()
	if !isAllowed(c.RemoteAddr()) {
		return
	}
	dst, err := originalDst(c)
	if err != nil {
		log.Printf("original dst: %v", err)
		return
	}
	up, err := socksConnect(dst)
	if err != nil {
		return
	}
	defer up.Close()
	c.SetNoDelay(true)
	done := make(chan struct{}, 2)
	pipe := func(dst, src net.Conn) {
		io.Copy(dst, src)
		if t, ok := dst.(*net.TCPConn); ok {
			t.CloseWrite()
		}
		done <- struct{}{}
	}
	go pipe(up, c)
	go pipe(c, up)
	<-done
	<-done
}

// originalDst reads the pre-NAT destination (SO_ORIGINAL_DST = 80) of a redirected connection.
func originalDst(c *net.TCPConn) (string, error) {
	raw, err := c.SyscallConn()
	if err != nil {
		return "", err
	}
	var addr string
	var serr error
	err = raw.Control(func(fd uintptr) {
		// The 16-byte sockaddr_in fits in IPv6Mreq's 20-byte buffer.
		m, e := syscall.GetsockoptIPv6Mreq(int(fd), syscall.IPPROTO_IP, 80)
		if e != nil {
			serr = e
			return
		}
		port := binary.BigEndian.Uint16(m.Multiaddr[2:4])
		ip := net.IPv4(m.Multiaddr[4], m.Multiaddr[5], m.Multiaddr[6], m.Multiaddr[7])
		addr = fmt.Sprintf("%s:%d", ip, port)
	})
	if err != nil {
		return "", err
	}
	return addr, serr
}

// socksConnect opens a connection to dst ("a.b.c.d:port") through the phone.
func socksConnect(dst string) (*net.TCPConn, error) {
	host, portStr, _ := net.SplitHostPort(dst)
	ip := net.ParseIP(host).To4()
	var port int
	fmt.Sscanf(portStr, "%d", &port)
	if ip == nil {
		return nil, errors.New("ipv4 only")
	}
	c, err := net.DialTimeout("tcp", *socksAddr, 5*time.Second)
	if err != nil {
		return nil, err
	}
	tc := c.(*net.TCPConn)
	tc.SetNoDelay(true)
	tc.SetDeadline(time.Now().Add(20 * time.Second))
	req := []byte{5, 1, 0, 5, 1, 0, 1, ip[0], ip[1], ip[2], ip[3], byte(port >> 8), byte(port)}
	if _, err := tc.Write(req); err != nil {
		tc.Close()
		return nil, err
	}
	var resp [12]byte // 2 (method) + 10 (reply with IPv4 bind address)
	if _, err := io.ReadFull(tc, resp[:]); err != nil || resp[1] != 0 || resp[3] != 0 {
		tc.Close()
		if err == nil {
			err = fmt.Errorf("socks reply %d", resp[3])
		}
		return nil, err
	}
	tc.SetDeadline(time.Time{})
	return tc, nil
}

// ---------- DNS ----------

type cached struct {
	resp    []byte
	expires time.Time
}

var (
	cacheMu sync.Mutex
	cache   = map[string]cached{}
)

// serveDNS answers on one address; it retries until the address exists
// (the Waydroid bridge appears only once Android has started).
func serveDNS(addr string) {
	var pc net.PacketConn
	for {
		var err error
		if pc, err = net.ListenPacket("udp4", addr); err == nil {
			break
		}
		time.Sleep(5 * time.Second)
	}
	log.Printf("DNS on %s", addr)
	buf := make([]byte, 4096)
	for {
		n, from, err := pc.ReadFrom(buf)
		if err != nil {
			continue
		}
		if !isAllowed(from) || n < 12 {
			continue
		}
		q := append([]byte(nil), buf[:n]...)
		go func() {
			if r := resolve(q); r != nil {
				pc.WriteTo(r, from)
			}
		}()
	}
}

// resolve answers one DNS query (wire format), from the cache or over TCP.
func resolve(q []byte) []byte {
	key := string(q[2:]) // question without the ID
	cacheMu.Lock()
	if e, ok := cache[key]; ok && time.Now().Before(e.expires) {
		cacheMu.Unlock()
		r := append([]byte(nil), e.resp...)
		copy(r[:2], q[:2])
		return r
	}
	cacheMu.Unlock()
	for _, up := range strings.Split(*upstreams, ",") {
		r, err := queryTCP(up, q)
		if err != nil {
			continue
		}
		if ttl := minTTL(r); ttl > 0 {
			cacheMu.Lock()
			if len(cache) > 4096 {
				cache = map[string]cached{}
			}
			cache[key] = cached{r, time.Now().Add(time.Duration(ttl) * time.Second)}
			cacheMu.Unlock()
		}
		return r
	}
	return nil
}

func queryTCP(upstream string, q []byte) ([]byte, error) {
	c, err := socksConnect(upstream)
	if err != nil {
		return nil, err
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(5 * time.Second))
	msg := make([]byte, 2+len(q))
	binary.BigEndian.PutUint16(msg, uint16(len(q)))
	copy(msg[2:], q)
	if _, err := c.Write(msg); err != nil {
		return nil, err
	}
	var l [2]byte
	if _, err := io.ReadFull(c, l[:]); err != nil {
		return nil, err
	}
	r := make([]byte, binary.BigEndian.Uint16(l[:]))
	_, err = io.ReadFull(c, r)
	return r, err
}

// minTTL returns the smallest answer TTL (capped to 30..600 s), 0 if none/unparsable.
func minTTL(m []byte) uint32 {
	if len(m) < 12 || m[3]&0x0f != 0 { // RCODE != NOERROR: don't cache
		return 0
	}
	qd, an := binary.BigEndian.Uint16(m[4:]), binary.BigEndian.Uint16(m[6:])
	off := 12
	skipName := func() bool {
		for off < len(m) {
			l := int(m[off])
			if l&0xc0 == 0xc0 {
				off += 2
				return off <= len(m)
			}
			off++
			if l == 0 {
				return true
			}
			off += l
		}
		return false
	}
	for i := 0; i < int(qd); i++ {
		if !skipName() {
			return 0
		}
		off += 4
	}
	var ttl uint32
	for i := 0; i < int(an); i++ {
		if !skipName() || off+10 > len(m) {
			return 0
		}
		t := binary.BigEndian.Uint32(m[off+4:])
		if ttl == 0 || t < ttl {
			ttl = t
		}
		off += 10 + int(binary.BigEndian.Uint16(m[off+8:]))
	}
	if ttl == 0 {
		return 0
	}
	if ttl < 30 {
		ttl = 30
	}
	if ttl > 600 {
		ttl = 600
	}
	return ttl
}
