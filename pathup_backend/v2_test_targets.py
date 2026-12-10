"""The disposable databases authorized on the isolated local V2 instance."""

PHASE_1_TEST_NAMES = ('test_pathup_db_v2_baseline', 'test_pathup_db_v2_regression')
PHASE_2A_BENCH_NAMES = ('test_pathup_db_v2_phase2a_bench', 'test_pathup_db_v2_phase2a_bench_replay')
PHASE_2A_TEST_NAMES = ('test_pathup_db_v2_phase2a_clean', *PHASE_2A_BENCH_NAMES)
PHASE_2B_BENCH_NAMES = ('test_pathup_db_v2_phase2b_bench', 'test_pathup_db_v2_phase2b_bench_replay')
PHASE_2B_TEST_NAMES = ('test_pathup_db_v2_phase2b_clean', 'test_pathup_db_v2_phase2b_upgrade', *PHASE_2B_BENCH_NAMES)
PHASE_2C_TEST_NAMES = ('test_pathup_db_v2_phase2c_clean', 'test_pathup_db_v2_phase2c_security',
                       'test_pathup_db_v2_phase2c_bench', 'test_pathup_db_v2_phase2c_fresh')
PHASE_3A_TEST_NAMES = ('test_pathup_db_v2_phase3a_app', 'test_pathup_db_v2_phase3a_bench',
                     'test_pathup_db_v2_phase3a_security', 'test_pathup_db_v2_phase3a_shadow')
TEST_NAMES = (*PHASE_1_TEST_NAMES, *PHASE_2A_TEST_NAMES, *PHASE_2B_TEST_NAMES, *PHASE_2C_TEST_NAMES,
              *PHASE_3A_TEST_NAMES, 'test_pathup_db_v2_phase3b0')
