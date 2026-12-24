package main

import (
	"context"
	"crypto/tls"
	"fmt"
	"net"
	"os"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: go_pgx_test <dsn>")
		os.Exit(2)
	}
	ctx := context.Background()
	cfg, err := pgxpool.ParseConfig(os.Args[1])
	if err != nil {
		fmt.Fprintf(os.Stderr, "pgxpool.ParseConfig error: %v\n", err)
		os.Exit(1)
	}

	// Honor libpq-style PGHOSTADDR so TLS-SNI connects to the gateway IP while preserving SNI ServerName.
	if hostAddr := os.Getenv("PGHOSTADDR"); hostAddr != "" {
		sniHost := cfg.ConnConfig.Host
		if cfg.ConnConfig.TLSConfig != nil && sniHost != "" {
			cfg.ConnConfig.TLSConfig.ServerName = sniHost
		} else if os.Getenv("PGSSLMODE") == "require" || os.Getenv("PGSSLMODE") == "prefer" {
			cfg.ConnConfig.TLSConfig = &tls.Config{
				ServerName:         sniHost,
				InsecureSkipVerify: true,
			}
		}
		targetPort := fmt.Sprintf("%d", cfg.ConnConfig.Port)
		dialer := &net.Dialer{Timeout: 10 * time.Second}
		cfg.ConnConfig.DialFunc = func(dialCtx context.Context, network, _ string) (net.Conn, error) {
			return dialer.DialContext(dialCtx, network, net.JoinHostPort(hostAddr, targetPort))
		}
	}

	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		fmt.Fprintf(os.Stderr, "pgxpool.NewWithConfig error: %v\n", err)
		os.Exit(1)
	}
	defer pool.Close()

	_, err = pool.Exec(ctx, `
		DROP TABLE IF EXISTS go_pgx_items;
		CREATE TABLE go_pgx_items (
			id INT PRIMARY KEY,
			sku TEXT NOT NULL,
			qty INT NOT NULL,
			active BOOLEAN NOT NULL
		);
	`)
	if err != nil {
		fmt.Fprintf(os.Stderr, "DDL error: %v\n", err)
		os.Exit(1)
	}

	rows := make([][]any, 0, 200)
	for i := 1; i <= 200; i++ {
		rows = append(rows, []any{i, fmt.Sprintf("GO-SKU-%04d", i), i * 3, i%2 == 0})
	}
	n, err := pool.CopyFrom(ctx, pgx.Identifier{"go_pgx_items"}, []string{"id", "sku", "qty", "active"}, pgx.CopyFromRows(rows))
	if err != nil || n != 200 {
		fmt.Fprintf(os.Stderr, "CopyFrom failed: n=%d err=%v\n", n, err)
		os.Exit(1)
	}

	tx, err := pool.Begin(ctx)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Begin failed: %v\n", err)
		os.Exit(1)
	}
	batch := &pgx.Batch{}
	batch.Queue("UPDATE go_pgx_items SET qty = qty + 10 WHERE id <= $1", 50)
	batch.Queue("DELETE FROM go_pgx_items WHERE id > $1", 180)
	batch.Queue("SELECT COUNT(*), SUM(qty) FROM go_pgx_items")
	br := tx.SendBatch(ctx, batch)
	if _, err := br.Exec(); err != nil {
		fmt.Fprintf(os.Stderr, "batch update failed: %v\n", err)
		os.Exit(1)
	}
	if _, err := br.Exec(); err != nil {
		fmt.Fprintf(os.Stderr, "batch delete failed: %v\n", err)
		os.Exit(1)
	}
	var cnt, total int64
	if err := br.QueryRow().Scan(&cnt, &total); err != nil {
		fmt.Fprintf(os.Stderr, "batch query failed: %v\n", err)
		os.Exit(1)
	}
	if err := br.Close(); err != nil {
		fmt.Fprintf(os.Stderr, "batch close failed: %v\n", err)
		os.Exit(1)
	}
	if err := tx.Commit(ctx); err != nil {
		fmt.Fprintf(os.Stderr, "commit failed: %v\n", err)
		os.Exit(1)
	}

	if cnt != 180 || total != 49370 {
		fmt.Fprintf(os.Stderr, "pgx verification mismatch: cnt=%d total=%d (want 180, 49370)\n", cnt, total)
		os.Exit(1)
	}
	fmt.Printf("Go pgx/v5 verified: CopyFrom=%d rows, batch tx cnt=%d sum=%d\n", n, cnt, total)
}
