-- The caller supplies the IDs of a newly created, disposable org and its first event.
BEGIN;
CREATE TEMP TABLE event_map (
    n integer PRIMARY KEY, event_id text NOT NULL, type_id text NOT NULL
) ON COMMIT DROP;
INSERT INTO event_map VALUES (0, :'event', :'kind');
INSERT INTO event_map
SELECT n,gen_random_uuid()::text,gen_random_uuid()::text FROM generate_series(1,99) AS n;
INSERT INTO events(id,org_id,team_id,title,description,timezone,starts_at_local,ends_at_local,starts_at,ends_at,status)
SELECT event_id, :'org', :'other_team', 'Fixture event ' || n,'','UTC',
       (CURRENT_DATE + 365)::timestamp,(CURRENT_DATE + 366)::timestamp,
       CURRENT_DATE + 365,CURRENT_DATE + 366,'published' FROM event_map WHERE n>0;
INSERT INTO ticket_types(id,event_id,name,price_cents,quantity)
SELECT type_id,event_id,'Admission',2500,10000 FROM event_map WHERE n>0;
CREATE TEMP TABLE sales ON COMMIT DROP AS
SELECT gen_random_uuid()::text AS order_id, m.event_id, m.type_id
FROM generate_series(1,5000) AS g(n)
JOIN event_map m ON m.n=CASE WHEN g.n<=2500 THEN 0 ELSE 1+((g.n-2501)%99) END;
INSERT INTO orders(id,user_id,event_id,total_cents,status)
SELECT order_id, :'buyer',event_id,5000,'paid' FROM sales;
INSERT INTO order_lines(order_id,ticket_type_id,quantity,price_cents)
SELECT order_id,type_id,2,2500 FROM sales;
INSERT INTO tickets(order_id,event_id,ticket_type_id,holder_email,holder_name,price_cents)
SELECT order_id,event_id,type_id, :'email','Fixture holder',2500 FROM sales CROSS JOIN generate_series(1,2);
INSERT INTO ledger(org_id,order_id,type,amount_cents)
SELECT :'org',order_id,'payment',5000 FROM sales;
UPDATE ticket_types t SET allocated=s.units FROM
(SELECT type_id, count(*) * 2 AS units FROM sales GROUP BY type_id) s WHERE t.id=s.type_id;
COMMIT;
ANALYZE events;
ANALYZE orders;
ANALYZE order_lines;
ANALYZE tickets;
ANALYZE ledger;
