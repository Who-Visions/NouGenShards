/*
** ngs_batchsig.h -- opt-in Merkle-batched signing for ngs_remember_many.
** Kept out of ngs.h so the pinned public header stays byte-identical.
**
** NGS_WRITE_BATCH_SIGN: sign the batch once, over an RFC 9162-style Merkle
** root of its fact ids, instead of signing every fact. Facts in the batch
** carry an all-zero sig field; a BATCH seal record follows them and
** ngs_verify checks the root and its signature. Batches of one, and
** batches too large for one segment, are signed per fact as before.
*/
#ifndef NGS_BATCHSIG_H
#define NGS_BATCHSIG_H
#define NGS_WRITE_BATCH_SIGN 0x00010000
#endif
