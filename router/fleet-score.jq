# Keep the last 12 paired observations in RAM. Expire history on a clock jump,
# a missed window, or a change of either server. A slot number is not an identity.
def ms: (try (tonumber > 0) catch false);
def tag($i): "main-\($i+1)-out";
def clean($i): .paths[$i] | (.ip | ms) and (.web | ms) and .live > 0;
def broken($i): .paths[$i] | .ip=="wrong_ip" or ((.ip | ms | not) and (.web | ms | not));
def lead($i; $j):
    if clean($i) and clean($j) then
    (.paths[$i].web | tonumber) as $fast |
    (.paths[$j].web | tonumber) as $slow |
    ($fast + 300 < $slow and $fast * 1.25 < $slow) else false end;
($samples | split("\n") | map(select(length>0) | split(" ") |
    if length!=4 or any(.[]; length==0) then error("missing probe") else
    {name:.[0],ip:.[1],web:.[2],live:(.[3]|tonumber)} end)) as $p |
if ($p|length)!=2 then error("missing slot") else . end |
($p | map(.name)) as $names |
(if .version==2 and .names==$names and $now-.t>=35 and $now-.t<150 then . else {} end) as $prev |
{t:$now,alternate:(($prev.round // 0)%2==1),control:(($direct|ms) and $dns=="yes"),paths:$p} as $row |
(($prev.history // []) + [$row] | .[-12:]) as $h |
(if $active==tag(1) then 1 else 0 end) as $i |
(1-$i) as $j |
# Prefer a reliable path over a single low delay. Fail over immediately on a
# complete failure. Switching for speed requires a sustained lead and a hold.
([$h[-3:][] | select((clean($i)|not) and clean($j))] | length) as $losses |
([$h[-5:][] | select(lead($j;$i))] | length) as $wins |
($prev.switched // 0) as $last |
(if ($row|clean($j)) and (
    ($row|broken($i)) or
    (($row|clean($i)|not) and $losses>=2) or
    ($wins>=4 and ($now-$last)>=600 and all($h[-6:][];clean($j)))
) then $j else $i end) as $choice |
{version:2,t:$now,round:(($prev.round // 0)+1),names:$names,history:$h,
 selected:tag($choice),switched:(if $choice!=$i then $now else $last end)}
