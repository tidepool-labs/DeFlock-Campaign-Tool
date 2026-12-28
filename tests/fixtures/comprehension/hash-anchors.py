# Frozen nonsecret SHA anchors relocated from the comprehension fixtures.
# Each annotation covers exactly one reviewed-style public/test digest,
# following tests/test_records_runtime.py; no scanner policy is changed.
# The test oracle restores tokens ONLY in fresh synthetic runtime copies.
{
    '0000000000000000000000000000000000000000000000000000000000000001': '048fe71967a6bde94096270ef09f388adb3ea57f85d6f8b4cf19e12bed2e77a3',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000002': '0c1374a6cdba0b2563bd500e754273e65a80852358e15b004e24bfef034834eb',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000003': '10bc94b089148b3bd77d24cdf366c005385a3465902864e0a71bf529ac83ff7d',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000004': '128eed8b122adf21ca8f06380185b4c73704bb6f5c766c24858e0b99b932cd74',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000005': '1ad3d51fabf2dba0cfc3b112f9fef9825cf5344daa1ffd598c3adb23d9cd3394',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000006': '2825d09e60945d3c22555141f17cabe40e28eb2af3284009df55ff1367cd6cee',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    # Re-pin after EXTRACT_LEDGER_BUSY (DFB-LEDGER-BUSY-1): a locked ledger in the extract stage is a warn.
    # Re-pin after --catalog-new-adoptions (stage 8, catalog_new): opt-in extract flag, default off.
    # Re-pin after DF-1618: run_stages takes the opt-in worker-side writer lease before any stage work.
    # Re-pin after AGE-1709: run_stages reports PORTAL_PRESERVE_PENDING from the portal preserve step.
    # Re-pin after AGE-744: digest_gates does not count G-signed packet proposals (prop_pkt_).
    # Re-pin after AGE-6674: run_stages outputs loses the usage-digest hook that nothing ever switched on.
    # Re-pin after AGE-7715: run_stages refuses a mail-adoption file that still names a policy.
    # Re-pin after AGE-7945: a comment in run_stages no longer names a script that left.
    # Re-pin after AGE-8134: run_stages makes no catalog; the extract flag for it is accepted and named.
    # Re-pin after AGE-8431: run_stages starts the mail adoption once; the backup is made inside it.
    # Re-pin after AGE-8517: run_stages loses its stages delta and digest_gates.
    # Re-pin after AGE-6830: the CLI uses the shared stage alarm exception.
    # Re-pin after AGE-10061: verify idle portal blocks under the queue lock.
    # Re-pin after AGE-10061: a size refusal without a recorded status is a proven portal block.
    '0000000000000000000000000000000000000000000000000000000000000007': '094af8ed4cb9bcb39a7410c9ca9aba06523f2764540713be5a414b7c2c81d24e',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000008': '4dbba442fd931c7f589a1dafe8c3dd6c440a2cd58a39fadfbb2a0ac0ce3f71e6',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000009': '593e07418bb7c85c3cd806d5d795872da1e6cc4cf07eaf169908ef6ed94299af',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000000a': '5ed0b87eece77d6792f057e7bb006c3ef139b4cf11970ffceee9772759479f39',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000000b': '6373da4f1861046b175230dcaf78f9a51ecd8be69aa3279e38c635941f1630a5',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000000c': '6532b8f53407de515c35ddd0e5cd3cd77576bf9ed6d398b3a7c2766c41a439ac',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000000d': '392e170235f0205b067d24cb5abfdc45b6c8aa92709cee9d03960cf45edee80c',  # pragma: allowlist secret -- FA1301 ledger base-schema guard source hash
    '000000000000000000000000000000000000000000000000000000000000000e': '7fbd329a85e0df46b1958a90bf182667a904b63691f8f6289391e362ded32b0f',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000010': '9b6edc8637c4c6163c31081bcf505e4622c3c9c52ba38b75c6a58bb345e9c316',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000011': '9bf570da2e8f918d1dcec888dbabf86bac5a36b2aa9632576aa2b6937b5a3814',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000012': '683cb632e3845ecb2687e0b586efaac538b9fcff7744e5e9d834fd79f932529a',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000013': 'a004ea5f37a06b97995ab8ce52299e00d25e224b467fd6207a38a18f34fdc430',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000014': 'a21f2d7c5dcc6cc283a9b7f935d799e73692141d76017272cc8a031478caf7ce',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000015': 'ac47dbf34d9a06bfe1dbc95081e94bb5c87d213671a977da23395e9e82b66421',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000016': 'ae3771242b2f4fdc43414653f1791f9b9b7ab6ba4c4a6d07beff2a90ec698de3',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000017': 'b232523806abce2cb6440df5147cdd37686e98f375c58f8e8f97b10efd3a3d5b',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000018': 'bb3046129d4ada92a109fb344b90bd02efebd384519e7a6b61d4956d244acbd6',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000019': 'c4e9d5256fb2701b73c87263dabc6fb02c384a8a529ebeae994eb541478ea42b',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000001a': 'c8351144e34b46ad6bc2b78c0941a4ae2494ff67aaea9494aac72d708ebbf291',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000001b': 'cac236071898c2544d0a1461ac783ad8a9da439b1d70c28bb452e5f398690550',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000001c': '4c9b6f9e3653625774077ee522de259cc27a884324acc87809088236f4a0e8b5',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000001d': 'd385407386b177116ba699f5e7e41ebbe6f8e8cc9428ec0a974177c1459d13d6',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000001e': 'dcbc65c34bc44ebc57826f0f9c74ec6234eb8ba1d2e83137ebf254f8731b6ae3',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000001f': 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000020': 'e61044f25b805f2fa86147f2fc7e74e2f78334647fa0703f7c7dc401c2a9c724',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000021': 'e982f624544c556f40ce4af14d3d391381f5fc2ed7db0ec2788b10fd69474204',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000022': 'ea8e64f212558438e42791dd5a6bac53aa844c14feabd75621e5ce4456d853f6',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000023': 'f0acd003ccfa2c9ba3ce30b249f4f38267edded9eff27eed1d5d0b603a36cc0c',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    # Re-pin after AGE-6488: the adoption stage may list the message numbers it marked read (mail_seen).
    # Re-pin after AGE-8220: the report schema takes eight stages or the six without delta and digest_gates.
    '0000000000000000000000000000000000000000000000000000000000000024': '3342affa59603c79186996ebc66102d85014d1d2ac5510c8ebcdb251a9a658f6',  # pragma: allowlist secret -- ARRIVAL-MAIL-1 adds mail to the run-report source enum
    '0000000000000000000000000000000000000000000000000000000000000025': '1d4e8a86fd9da3f57ba1a5403aef4825b33205a6a030c6c8f02b099668c528e0',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000026': '2287e6efd955bf0970bad260399a23bfb0053d8ac879826a9fb80714743c4ee1',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000027': '2c59c77c5492f0caa631715beaa5a44511730048129bb02d2b754be3f2201524',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000028': '5514ae053bb442b6a061c010baea2bbd0551b98da13914073db32cf686bd1b53',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '0000000000000000000000000000000000000000000000000000000000000029': '83060ef09db5cfe36f7b43ae228450942d4cfd8922333443e758180be3894d94',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000002a': '8347f3029f18e5eeedac5588d073c16d1eb8ec3b8528de4404a899386869b488',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000002b': '91ad1c4f92f90353567da6ef2a328014b7c5f5d110d0f58dcf5227249767736a',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000002c': '92446770e42c0fec2d150bc9e988b87b4301720db217117842ee4619b5b929dd',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000002d': '968af1c562bbfed4e0dbadaa162d84fb684d2b8606ba3e23dcb400597bbfbe24',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000002e': 'a328d66f6bcb7e546c21ed1b97eadf85c6cd6b4bd4c861d1a30c13e63133ac47',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000000000000000000000000002f': 'f11952105cc2863856f8bd5c0254eda3067230fafdcfc51e411c65597962649e',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
    '000000000000000000000000000000000000000f': '93995a1a615f6aaca7bfb0fbeb39a7f3aa367997',  # pragma: allowlist secret -- frozen nonsecret fixture/source hash
}
